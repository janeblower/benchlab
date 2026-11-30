//! Standalone verified UDP load: rustc -O --edition=2024 udp_load.rs
use std::{
    io::{self, BufRead, Read, Write},
    net::{SocketAddr, TcpStream, UdpSocket},
    sync::{Arc, Barrier},
    time::{Duration, Instant},
};
fn flow(
    proxy: SocketAddr,
    target: SocketAddr,
    id: usize,
    packets: usize,
    size: usize,
    burst: usize,
    barrier: Arc<Barrier>,
) -> io::Result<()> {
    let mut control = TcpStream::connect(proxy)?;
    control.set_read_timeout(Some(Duration::from_secs(3)))?;
    control.write_all(&[5, 1, 0])?;
    let mut auth = [0; 2];
    control.read_exact(&mut auth)?;
    if auth != [5, 0] {
        return Err(io::Error::other("SOCKS auth"));
    }
    control.write_all(&[5, 3, 0, 1, 0, 0, 0, 0, 0, 0])?;
    let mut reply = [0; 10];
    control.read_exact(&mut reply)?;
    if reply[..4] != [5, 0, 0, 1] {
        return Err(io::Error::other("SOCKS UDP response"));
    }
    let peer = SocketAddr::from((
        [reply[4], reply[5], reply[6], reply[7]],
        u16::from_be_bytes([reply[8], reply[9]]),
    ));
    let socket = UdpSocket::bind("127.0.0.1:0")?;
    socket.connect(peer)?;
    socket.set_read_timeout(Some(Duration::from_secs(3)))?;
    let SocketAddr::V4(target) = target else {
        return Err(io::Error::other("IPv4 target required"));
    };
    let mut frame = vec![id as u8; 10 + size];
    frame[..4].copy_from_slice(&[0, 0, 0, 1]);
    frame[4..8].copy_from_slice(&target.ip().octets());
    frame[8..10].copy_from_slice(&target.port().to_be_bytes());
    let mut received = vec![0; 65535];
    let mut run = |count: usize, offset: u64| -> io::Result<()> {
        for first in (0..count).step_by(burst) {
            let n = burst.min(count - first);
            for i in 0..n {
                frame[10..18].copy_from_slice(&(offset + (first + i) as u64).to_be_bytes());
                socket.send(&frame)?;
            }
            let mut seen = vec![false; n];
            for _ in 0..n {
                let len = socket.recv(&mut received)?;
                if len != frame.len()
                    || received[..10] != frame[..10]
                    || received[18..len].iter().any(|b| *b != id as u8)
                {
                    return Err(io::Error::other("UDP payload/header mismatch"));
                }
                let sequence = u64::from_be_bytes(received[10..18].try_into().unwrap());
                let index = sequence
                    .checked_sub(offset + first as u64)
                    .ok_or_else(|| io::Error::other("old UDP packet"))?
                    as usize;
                if index >= n || seen[index] {
                    return Err(io::Error::other("duplicate or out-of-window UDP sequence"));
                }
                seen[index] = true;
            }
        }
        Ok(())
    };
    run(256, 1 << 40)?;
    barrier.wait();
    barrier.wait();
    run(packets, 0)
}
fn set_recv_buffer(socket: &UdpSocket, bytes: i32) -> io::Result<()> {
    use std::os::fd::AsRawFd;
    unsafe extern "C" {
        fn setsockopt(fd: i32, level: i32, name: i32, value: *const i32, len: u32) -> i32;
    }
    const SOL_SOCKET: i32 = 1;
    const SO_RCVBUF: i32 = 8;
    // SAFETY: a valid socket and a pointer to an i32 of the length passed.
    match unsafe { setsockopt(socket.as_raw_fd(), SOL_SOCKET, SO_RCVBUF, &bytes, 4) } {
        0 => Ok(()),
        _ => Err(io::Error::last_os_error()),
    }
}
fn main() -> io::Result<()> {
    let args: Vec<_> = std::env::args().collect();
    if args[1] == "echo" {
        let socket = UdpSocket::bind(&args[2])?;
        set_recv_buffer(&socket, 4 * 1024 * 1024)?;
        println!("READY");
        io::stdout().flush()?;
        let mut data = vec![0; 65535];
        loop {
            let (n, from) = socket.recv_from(&mut data)?;
            socket.send_to(&data[..n], from)?;
        }
    }
    let proxy: SocketAddr = args[2].parse().unwrap();
    let target: SocketAddr = args[3].parse().unwrap();
    let clients: usize = args[4].parse().unwrap();
    let packets: usize = args[5].parse().unwrap();
    let size: usize = args[6].parse().unwrap();
    let burst: usize = args[7].parse().unwrap();
    assert!((8..=60000).contains(&size) && burst > 0);
    let barrier = Arc::new(Barrier::new(clients + 1));
    let jobs: Vec<_> = (0..clients)
        .map(|id| {
            let barrier = barrier.clone();
            std::thread::spawn(move || {
                let result = flow(proxy, target, id, packets, size, burst, barrier);
                if result.is_err() {
                    eprintln!("flow{id}: {result:?}");
                    std::process::exit(1);
                }
            })
        })
        .collect();
    barrier.wait();
    println!("READY");
    io::stdout().flush()?;
    let mut line = String::new();
    io::stdin().lock().read_line(&mut line)?;
    if line.trim() != "GO" {
        return Err(io::Error::other("missing GO"));
    }
    let start = Instant::now();
    barrier.wait();
    for job in jobs {
        job.join().unwrap();
    }
    println!(
        "{{\"clients\":{clients},\"packets\":{},\"bytes_each_way\":{},\"seconds\":{}}}",
        clients * packets,
        clients * packets * size,
        start.elapsed().as_secs_f64()
    );
    Ok(())
}
