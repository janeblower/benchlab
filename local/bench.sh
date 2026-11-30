#!/bin/sh
# Measures the proxy as a tproxy -> direct gateway between network namespaces:
#
#   client --veth-- proxy --veth-- target
#
# No bridge and no namespace of the host sit on the path, so a packet crosses only the proxy's
# stack and the peers' own. veth hands a packet to its receiver in a softirq on the sender's CPU,
# which would charge the peers' TCP to the proxy, so RPS steers each device's receive to the CPUs
# of the side that owns it, as a NIC's queues would. Threaded NAPI would do the same, but WSL
# hides kernel threads from its distributions and they could not be pinned. The proxy gets half
# of the CPUs, the client and target the other half.
#
#   local/bench.sh [-f] [implementation...]     default: sing-box ours
#   Per-protocol rows and comparisons with other cores: ../bench.
#   OURS_REPO    the ours checkout, ../ours next to this repository by default
#
#   -f           profile under 8 clients and draw flamegraphs instead of the memory figures
#   SING_BOX     sing-box binary, from PATH by default; -f needs one with symbols
#   XRAY         Xray binary, from PATH by default; it has no frame pointers, so not with -f
#   CLASH        clash-rs binary, from PATH by default; it has no frame pointers either
#   OURS_BIN     our binary, built from the tree by default; -f needs one built as it builds it
#   CONNTRACK=1  register conntrack in the proxy's namespace, as a gateway with NAT has it
#   BIGTCP=n     let the links carry GSO and GRO packets of n bytes (BIG TCP above 65536)
#   SOCKET=1     let packets of a transparent socket's connection skip tproxy; early demux then
#                finds their route in the socket instead of looking it up through the rules
#   RFS=1        steer each flow's receive to the CPU that reads it, as aRFS on a NIC would
#   UDP=1        the clients send UDP (iperf3 -u, unlimited) instead of TCP
#   HELD=0       skip the held-connection memory rows
#   RUNS         -f runs per implementation, interleaved; medians are reported (default 3)
#   CLIENTS      -f profile under this many clients (default 8)
#   OUT          where -f writes (default target/bench)
#
# CPU is counted on the proxy's CPUs: the proxy and its softirqs, which is what a gateway pays per
# gigabyte. "process" is the proxy's own share of it.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
cd "${OURS_REPO:-$here/../../ours}"
root=$(pwd)
scenario=$root/tests/e2e/scenarios/tproxy-direct
bin=$root/tests/e2e/bin
flame=
if [ "${1:-}" = -f ]; then
	flame=1
	shift
fi
[ $# -gt 0 ] || set -- sing-box ours
RUNS=${RUNS:-3}
CLIENTS=${CLIENTS:-8}
CONNTRACK=${CONNTRACK:-0}
BIGTCP=${BIGTCP:-}
SOCKET=${SOCKET:-0}
RFS=${RFS:-0}
UDP=${UDP:-0}
HELD=${HELD:-1}
OUT=${OUT:-$root/target/bench}

cpus=$(nproc)
half=$((cpus / 2))
proxy_cpus=0-$((half - 1))
peer_cpus=$half-$((cpus - 1))

sudo modprobe -a nft_tproxy nf_tproxy_ipv4 nf_tproxy_ipv6 nft_fib_inet xt_socket veth

target=x86_64-unknown-linux-musl
case " $* " in
*" ours "*)
	if [ -n "${OURS_BIN:-}" ]; then
		ours=$OURS_BIN
	elif [ -n "$flame" ]; then
		# perf walks stacks by frame pointers and cannot symbolize a static PIE.
		RUSTFLAGS="-C force-frame-pointers=yes -C relocation-model=static -C target-feature=+crt-static" \
			CARGO_PROFILE_RELEASE_DEBUG=line-tables-only CARGO_PROFILE_RELEASE_STRIP=none \
			cargo build -q --release -p ours --target $target --target-dir target/bench-profile
		ours=$root/target/bench-profile/$target/release/ours
	else
		cargo build -q --release -p ours --target $target
		ours=${CARGO_TARGET_DIR:-$root/target}/$target/release/ours
	fi
	;;
esac
case " $* " in
*" sing-box "*)
	SING_BOX=${SING_BOX:-$(command -v sing-box || true)}
	[ -x "$SING_BOX" ] || { echo "no sing-box binary: set SING_BOX" >&2; exit 1; }
	;;
esac
case " $* " in
*" xray "*)
	XRAY=${XRAY:-$(command -v xray || true)}
	[ -x "$XRAY" ] || { echo "no Xray binary: set XRAY" >&2; exit 1; }
	[ -z "$flame" ] || { echo "xray cannot be profiled: no frame pointers" >&2; exit 1; }
	;;
esac
case " $* " in
*" clash "*)
	CLASH=${CLASH:-$(command -v clash-rs || command -v clash || true)}
	[ -x "$CLASH" ] || { echo "no clash-rs binary: set CLASH" >&2; exit 1; }
	[ -z "$flame" ] || { echo "clash-rs cannot be profiled: no frame pointers" >&2; exit 1; }
	;;
esac
if [ -n "$flame" ]; then
	# perf script reads symbols with libelf, which the perf of WSL is built without.
	perf=
	for p in "${PERF:-perf}" /usr/lib/linux-tools-*/perf; do
		if "$p" version --build-options 2>/dev/null | grep -q 'libelf: \[ on'; then
			perf=$p
			break
		fi
	done
	[ -n "$perf" ] || { echo "no perf with libelf: set PERF" >&2; exit 1; }
	for tool in inferno-collapse-perf inferno-flamegraph rustfilt; do
		command -v $tool >/dev/null || { echo "$tool not found: cargo install inferno rustfilt" >&2; exit 1; }
	done
fi

tmp=$(mktemp -d)

# Xray takes a configuration of its own: a transparent dokodemo-door and a direct outbound.
cat >"$tmp/xray.json" <<-'JSON'
	{
	  "log": { "loglevel": "warning" },
	  "inbounds": [{
	    "listen": "0.0.0.0", "port": 7895, "protocol": "dokodemo-door",
	    "settings": { "network": "tcp,udp", "followRedirect": true },
	    "streamSettings": { "sockopt": { "tproxy": "tproxy" } }
	  }],
	  "outbounds": [{ "protocol": "freedom", "settings": { "finalRules": [{ "action": "allow" }] } }]
	}
JSON
xray_config=$tmp/xray.json

# clash-rs takes YAML: a transparent port and the direct mode, with no rules to pick otherwise.
mkdir -p "$tmp/clash"
cat >"$tmp/clash/config.yaml" <<-'YAML'
	log-level: warning
	mode: direct
	tproxy-port: 7895
	allow-lan: true
YAML
clash_config=$tmp/clash/config.yaml

udp=
[ "$UDP" = 1 ] && udp="-u -b 0 -l 1400"
flows=$(cat /proc/sys/net/core/rps_sock_flow_entries)
trap 'down; sudo sysctl -qw net.core.rps_sock_flow_entries=$flows; rm -rf "$tmp"' EXIT
trap 'exit 130' INT TERM
# The table of where flows are read is global, unlike the rest of the setup.
[ "$RFS" = 1 ] && sudo sysctl -qw net.core.rps_sock_flow_entries=32768

ns() {
	name=$1
	shift
	sudo ip netns exec "sbb-$name" "$@"
}

down() {
	for name in client proxy target; do
		sudo ip netns pids "sbb-$name" 2>/dev/null | xargs -r sudo kill -9 2>/dev/null || true
		sudo ip netns del "sbb-$name" 2>/dev/null || true
	done
}

# Addresses <device> in namespace <name> and steers its receive to the CPUs in hex <mask>.
link() {
	ns "$1" ip addr add "$3" dev "$2"
	if [ -n "$BIGTCP" ]; then
		ns "$1" python3 -I "$here/link.py" "$2" "$BIGTCP"
	fi
	ns "$1" ip link set "$2" up
	ns "$1" sh -c "echo $4 > /sys/class/net/$2/queues/rx-0/rps_cpus"
	if [ "$RFS" = 1 ]; then
		ns "$1" sh -c "echo 32768 > /sys/class/net/$2/queues/rx-0/rps_flow_cnt"
	fi
}

up() {
	down
	for name in client proxy target; do
		sudo ip netns add "sbb-$name"
		ns $name ip link set lo up
	done
	sudo ip link add sbb-c netns sbb-client type veth peer name sbb-lan netns sbb-proxy
	sudo ip link add sbb-wan netns sbb-proxy type veth peer name sbb-t netns sbb-target
	proxy_mask=$(printf %x $(((1 << half) - 1)))
	peer_mask=$(printf %x $(((1 << cpus) - (1 << half))))
	link client sbb-c 10.200.1.10/24 $peer_mask
	link proxy sbb-lan 10.200.1.254/24 $proxy_mask
	link proxy sbb-wan 10.200.2.254/24 $proxy_mask
	link target sbb-t 10.200.2.10/24 $peer_mask

	ns client ip route add default via 10.200.1.254
	ns target ip addr add 203.0.113.10/32 dev lo
	ns proxy sysctl -qw net.ipv4.ip_forward=0
	ns proxy ip route add 203.0.113.0/24 via 10.200.2.10
	ns proxy ip rule add fwmark 1 lookup 100
	ns proxy ip route add local 0.0.0.0/0 dev lo table 100
	ns proxy nft -f - <<-'EOF'
		table inet bench {
			chain prerouting {
				type filter hook prerouting priority mangle + 1; policy accept;
				iifname "sbb-lan" fib daddr type local return
				iifname "sbb-lan" meta l4proto { tcp, udp } tproxy ip to :7895 meta mark set 1 accept
			}
		}
	EOF
	if [ "$CONNTRACK" = 1 ]; then
		ns proxy nft -f - <<-'EOF'
			table inet conntrack {
				chain prerouting {
					type filter hook prerouting priority filter; policy accept;
					ct state invalid drop
				}
			}
		EOF
	fi
	if [ "$SOCKET" = 1 ]; then
		# nft has the same match as "socket transparent 1", but the kernel of WSL is built without it.
		ns proxy iptables -t mangle -A PREROUTING -i sbb-lan -p tcp -m socket --transparent -j MARK --set-mark 1
		ns proxy nft insert rule inet bench prerouting iifname sbb-lan meta mark 1 accept
	fi

	for port in $(seq 5201 5208); do
		ns target taskset -c $peer_cpus iperf3 -s -B 203.0.113.10 -p $port -D
	done
	ns target sh -c "ulimit -n 1048576; exec taskset -c $peer_cpus python3 $bin/hold.py serve 203.0.113.10 7000" \
		>/dev/null 2>&1 &
}

# Starts <implementation> in the proxy namespace and sets pid.
start() {
	# Every run names its own configuration: a variable left from the run before would be taken
	# as this one's.
	case $1 in
	ours) cmd=$ours; mode=run; argument=-c; config=$scenario/ours.yaml ;;
	sing-box) cmd=$SING_BOX; mode=run; argument=-c; config=$scenario/sing-box.json ;;
	xray) cmd=$XRAY; mode=run; argument=-c; config=$xray_config ;;
	clash) cmd=$CLASH; mode=""; argument=-d; config=$tmp/clash ;;
	*) echo "unknown implementation: $1" >&2; exit 1 ;;
	esac
	ns proxy sh -c "ulimit -n 1048576; exec taskset -c $proxy_cpus '$cmd' $mode $argument '$config'" >"$tmp/proxy.log" 2>&1 &
	for _ in $(seq 100); do
		ns proxy ss -Hltn | grep -q :7895 && break
		sleep 0.1
	done
	ns proxy ss -Hltn | grep -q :7895 || { echo "$1 did not start:" >&2; cat "$tmp/proxy.log" >&2; exit 1; }
	pid=$(sudo ip netns pids sbb-proxy | head -1)
}

# Resident memory of the proxy process, in KiB.
rss() {
	awk '/^VmRSS/ { print $2 }' "/proc/$pid/status"
}

# CPU time the proxy process has used, in clock ticks of 1/100 s.
cpu() {
	awk '{ print $14 + $15 }' "/proc/$pid/stat"
}

# CPU time spent on the proxy's CPUs, in clock ticks of 1/100 s.
busy() {
	awk -v last=$((half - 1)) '/^cpu[0-9]/ && substr($1, 4) + 0 <= last { t += $2 + $3 + $4 + $7 + $8 + $9 }
		END { print t }' /proc/stat
}

# Runs <clients> iperf3 clients for <seconds>, each pinned to its own peer CPU and talking to its
# own server port; prints the total received rate in Gbit/s.
load() {
	ns client sh -c '
		for i in $(seq "$1"); do
			taskset -c $(($2 + (i - 1) % $2)) iperf3 -c 203.0.113.10 -p $((5200 + i)) -t "$3" -f g $4 &
		done
		wait' sh "$1" "$half" "$2" "$udp" | awk '/receiver/ { for (i = 2; i <= NF; i++) if ($i == "Gbits/sec") rate += $(i - 1) } END { print rate }'
}

# Prints the rate under <clients> clients and the CPU per gigabyte moved.
throughput() {
	b=$(busy)
	p=$(cpu)
	rate=$(load "$1" 10)
	b=$(($(busy) - b))
	p=$(($(cpu) - p))
	awk -v rate="$rate" -v b=$b -v p=$p 'BEGIN { gb = rate * 10 / 8
		printf "%.1f Gbit/s, %.3f CPU s/GB (process %.3f)", rate, b / 100 / gb, p / 100 / gb }'
}

# Opens <count> idle connections through the proxy; prints the proxy's memory and the growth per
# connection.
held() {
	idle=$(rss)
	ns client sh -c "ulimit -n 1048576; exec python3 $bin/hold.py connect 203.0.113.10 7000 $1" >"$tmp/hold" 2>&1 &
	for _ in $(seq 120); do
		grep -q ready "$tmp/hold" && break
		sleep 0.5
	done
	grep -q "ready $1" "$tmp/hold" || { echo "could not open $1 connections: $(cat "$tmp/hold")"; return; }
	sleep 2
	now=$(rss)
	sudo pkill -f "hold.py connect"
	awk -v now="$now" -v idle="$idle" -v count="$1" \
		'BEGIN { printf "%.1f MiB, %.2f KiB per connection", now / 1024, (now - idle) / count }'
	sleep 3
}

# Records the proxy's CPUs for 15 s under CLIENTS clients and keeps the stacks of the gateway: the
# proxy's threads and softirqs in any context. The rest is whatever else the host runs there.
profile() {
	run=$dir/$1.$2
	load "$CLIENTS" 25 >"$run.rate" &
	loader=$!
	sleep 5
	sudo "$perf" record -q -a -C $proxy_cpus -F 499 -g -o "$run.data" -- sleep 15 2>/dev/null
	wait $loader
	sudo "$perf" script -i "$run.data" 2>/dev/null | inferno-collapse-perf | rustfilt |
		awk '$0 ~ /^(shard-|sing-box|tokio-)/ || $0 ~ /;(net_rx_action|handle_softirqs);/' >"$run.folded"
	sudo rm -f "$run.data"
	awk -v rate="$(cat "$run.rate")" '{ ns += $NF } END { print rate, ns / 1e9 / (rate * 15 / 8) }' \
		"$run.folded" >"$run.cpu"
}

median() {
	sort -n | awk '{ v[NR] = $1 } END { print v[int((NR + 1) / 2)] }'
}

# Prints the median rate and CPU per gigabyte of <implementation> and draws its flamegraph.
report() {
	set -- "$1" "$(cat "$dir/$1".*.cpu | awk '{ print $1 }' | median)" "$(cat "$dir/$1".*.cpu | awk '{ print $2 }' | median)"
	shares=$(cat "$dir/$1".*.folded | awk '{ w = $NF; t += w }
		/^(shard-|sing-box|tokio-)/ { proc += w; if ($0 ~ /;(net_rx_action|handle_softirqs);/) irq += w }
		END { printf "process %.0f%% (its softirqs %.0f%%), softirq outside it %.0f%%", 100 * proc / t, 100 * irq / t, 100 * (t - proc) / t }')
	printf '%s\t%s Gbit/s\t%.3f CPU s/GB\t%s\n' "$1" "$2" "$3" "$shares" | tee -a "$dir/summary"
	cat "$dir/$1".*.folded | inferno-flamegraph --countname ns \
		--title "$1: tproxy -> direct, conntrack=$CONNTRACK, $2 Gbit/s, $(printf %.3f "$3") CPU s/GB" >"$dir/$1.svg"
}

if [ -n "$flame" ]; then
	dir=$OUT/conntrack-$CONNTRACK
	rm -rf "$dir"
	mkdir -p "$dir"
	for i in $(seq "$RUNS"); do
		for PROXY; do
			up
			start "$PROXY"
			profile "$PROXY" "$i"
			down
		done
	done
	for PROXY; do
		report "$PROXY"
	done
	echo "flamegraphs in $dir"
	exit
fi

for PROXY; do
	up
	start "$PROXY"
	echo "$PROXY"
	echo "  idle:              $(awk -v kib="$(rss)" 'BEGIN { printf "%.1f MiB", kib / 1024 }')"
	echo "  1 client:          $(throughput 1)"
	echo "  8 clients:         $(throughput 8)"
	if [ "$HELD" = 1 ]; then
		echo "  1000 connections:  $(held 1000)"
		echo "  10000 connections: $(held 10000)"
	fi
	down
done
