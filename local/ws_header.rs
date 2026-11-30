//! Standalone WebSocket header microbenchmark over the ours checkout next to this repository;
//! compile with rustc -O --edition=2024.
//! Arguments: frame count, then `valid` or `mixed` (one malformed frame per 1024).

#[allow(dead_code, reason = "only the header parser is benchmarked")]
#[path = "../../ours/modules/transports/ws/src/frame.rs"]
mod frame;

use std::{hint::black_box, time::Instant};

fn main() {
    let mut args = std::env::args().skip(1);
    let loops: usize = args.next().expect("frame count").parse().expect("integer frame count");
    let mixed = match args.next().as_deref() {
        Some("valid") => false,
        Some("mixed") => true,
        _ => panic!("mode must be valid or mixed"),
    };
    assert!(loops > 0);
    let headers: Vec<_> = [0, 125, 126, 65535, 65536, 1048576]
        .into_iter()
        .flat_map(|length| {
            [false, true].map(move |masked| {
                let mut bytes = Vec::new();
                frame::encode_header(true, frame::OP_BINARY, masked.then_some([1, 2, 3, 4]), length, &mut bytes);
                (bytes, if masked { frame::Side::Server } else { frame::Side::Client })
            })
        })
        .collect();
    let start = Instant::now();
    let mut checksum = 0u64;
    let mut errors = 0usize;
    for index in 0..loops {
        if mixed && index % 1024 == 1023 {
            let error = frame::decode_header(black_box(&[0xc2, 0])).unwrap_err();
            assert_eq!(error.kind(), std::io::ErrorKind::InvalidData);
            black_box(error);
            errors += 1;
            continue;
        }
        let (bytes, side) = black_box(&headers[index % headers.len()]);
        let header = frame::decode_header(black_box(bytes)).unwrap();
        frame::check_header(black_box(&header), *side, false).unwrap();
        checksum = checksum.wrapping_add(header.length);
    }
    let nanos = start.elapsed().as_nanos();
    assert_eq!(errors, if mixed { loops / 1024 } else { 0 });
    println!("{nanos} {} {errors}", black_box(checksum));
}
