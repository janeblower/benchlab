#!/bin/sh
# Plumbing and processes of the remote stand; lab/remote.py runs it as root on either host.
# Everything it adds is named blab-*/benchlab (plus routing table 100 and its rule, pref 100), so
# `down` removes exactly what `up` added. Processes are tracked by pidfiles in $BL_DIR/run with
# their start time, so a reused pid is never killed, and only those are ever killed.
#
#   client-up    BL_TOPO=nic: the iperf3 sink (5201 on the NIC) and the TCP/UDP echo on 7000/9000
#                at $BL_ADDR, and tproxy to :7895 for what this host itself sends to them over lo,
#                so the server side reaches them over the NIC. BL_TOPO=veth: netns blab-cli
#                10.88.1.2 --veth-- 10.88.1.1, its TCP/UDP taken by tproxy to :7895
#   server-up    the TLS 1.3 site $BL_ADDR:8443 that REALITY and ShadowTLS servers hand over to;
#                with BL_TOPO=veth also netns blab-tgt 10.88.2.2 --veth-- 10.88.2.1 with the sink
#                and the echo
#   down         both of them, the IRQ affinity, the port range, lo RPS and ip_forward back, the
#                cgroup and the interfaces of lab/wgcore.py gone
#   status       what of the above is present
#   quota US     cgroup $CG with cpu.max "US 10000"
#   forward      ip_forward on until `down`, for a WireGuard interface that routes the stand's
#                traffic instead of a proxy
#   tproxy on|off  the client's tproxy rule, off while such an interface routes it
#   start NAME CPUS NETNS|- CGROUP|- PROGRAM ARG...   background process, prints "pid start_ns"
#   waitport PID NETNS|- PORT t|u SECONDS START_NS   prints ms from START_NS to listening
#   waitlink PID IFNAME SECONDS START_NS   the same for an interface that is up
#   stop NAME
#
# Environment: BL_DIR, BL_LOAD (cpulist), BL_LOADMASK (hex), BL_IRQCPUS (space separated),
# BL_IRQ (pattern of /proc/interrupts lines to spread over BL_IRQCPUS, empty: leave them),
# BL_ADDR (this host's address), BL_TOPO (nic or veth).
set -u
PATH=$PATH:/usr/sbin:/sbin
RUN=$BL_DIR/run
CG=/sys/fs/cgroup/benchlab/proxy

rps() {
	echo "$BL_LOADMASK" > /sys/class/net/$1/queues/rx-0/rps_cpus
}

# lo carries the iperf3 client's leg to the proxy; its receive work goes where veth's did.
lo_rps_up() {
	[ -f $RUN/lo-rps.saved ] || cat /sys/class/net/lo/queues/rx-0/rps_cpus > $RUN/lo-rps.saved
	rps lo
}

lo_rps_down() {
	[ -f $RUN/lo-rps.saved ] || return 0
	cat $RUN/lo-rps.saved > /sys/class/net/lo/queues/rx-0/rps_cpus
	rm -f $RUN/lo-rps.saved
}

nsrps() {
	ip netns exec $1 sh -c "echo $BL_LOADMASK > /sys/class/net/$2/queues/rx-0/rps_cpus"
}

irqs() {
	awk -F: -v p="$BL_IRQ" '$0 ~ p { print $1 + 0 }' /proc/interrupts
}

irq_up() {
	[ -n "$BL_IRQ" ] || return 0
	[ -f $RUN/irq.saved ] || for i in $(irqs); do
		echo "$i $(cat /proc/irq/$i/smp_affinity_list)"
	done > $RUN/irq.saved
	count=$(echo $BL_IRQCPUS | wc -w)
	n=0
	for i in $(irqs); do
		echo $BL_IRQCPUS | cut -d' ' -f$((n % count + 1)) > /proc/irq/$i/smp_affinity_list 2>/dev/null
		n=$((n + 1))
	done
}

irq_down() {
	[ -f $RUN/irq.saved ] || return 0
	while read i c; do
		echo $c > /proc/irq/$i/smp_affinity_list 2>/dev/null
	done < $RUN/irq.saved
	rm -f $RUN/irq.saved
}

quota() {
	echo +cpu > /sys/fs/cgroup/cgroup.subtree_control
	mkdir -p $CG
	echo +cpu > /sys/fs/cgroup/benchlab/cgroup.subtree_control
	echo "$1 10000" > $CG/cpu.max
}

start() {
	name=$1 cpus=$2 netns=$3 cg=$4 prog=$(command -v "$5")
	shift 5
	set -- taskset -c "$cpus" "$prog" "$@"
	[ "$netns" = - ] || set -- ip netns exec "$netns" "$@"
	[ "$cg" = - ] || set -- sh -c 'echo $$ > "$0/cgroup.procs" && exec "$@"' "$cg" "$@"
	t=$(date +%s%N)
	ulimit -n 1048576
	cd /tmp
	nohup "$@" > $RUN/$name.log 2>&1 < /dev/null &
	pid=$!
	echo "$pid $(starttime $pid) $prog" > $RUN/$name.pid
	echo "$pid $t"
}

starttime() {
	sed 's/.*) //' /proc/$1/stat 2>/dev/null | cut -d' ' -f20
}

stop() {
	f=$RUN/$1.pid
	[ -f $f ] || return 0
	read pid since prog < $f
	if [ -n "$since" ] && [ "$(starttime $pid)" = "$since" ]; then
		kill $pid 2>/dev/null
		i=0
		while [ -d /proc/$pid ] && [ $i -lt 50 ]; do
			sleep 0.1
			i=$((i + 1))
		done
		[ -d /proc/$pid ] && kill -9 $pid 2>/dev/null
	fi
	rm -f $f
}

waitlink() {
	pid=$1 link=$2 deadline=$(($(date +%s) + $3)) t0=$4
	while [ $(date +%s) -le $deadline ]; do
		[ -d /proc/$pid ] || { echo exited; exit 3; }
		if ip link show "$link" up 2>/dev/null | grep -q UP; then
			echo $((($(date +%s%N) - t0) / 1000000))
			exit 0
		fi
		sleep 0.02
	done
	echo timeout
	exit 2
}

forward() {
	[ -f $RUN/forward.saved ] || cat /proc/sys/net/ipv4/ip_forward > $RUN/forward.saved
	echo 1 > /proc/sys/net/ipv4/ip_forward
}

# The proxies' own connections to the server and the target end in TIME_WAIT on these hosts;
# thousands of short connections a second would run the ports out within a test.
ports_up() {
	[ -f $RUN/ports.saved ] || {
		cat /proc/sys/net/ipv4/ip_local_port_range
		cat /proc/sys/net/ipv4/tcp_tw_reuse
	} > $RUN/ports.saved
	echo "1024 65535" > /proc/sys/net/ipv4/ip_local_port_range
	echo 1 > /proc/sys/net/ipv4/tcp_tw_reuse
}

ports_down() {
	[ -f $RUN/ports.saved ] || return 0
	{
		read range
		read reuse
	} < $RUN/ports.saved
	echo "$range" > /proc/sys/net/ipv4/ip_local_port_range
	echo "$reuse" > /proc/sys/net/ipv4/tcp_tw_reuse
	rm -f $RUN/ports.saved
}

# nic: only what arrives on lo for the sink and echo ports of this host is taken, which is what
# iperf3 and the agent here send. The server side's connections to them come in on the NIC, the
# proxy's own connections go to the server host, and the replies have these as source ports.
# The sink listens on 5301 and the NIC side of it is rewritten from and to 5201, statelessly:
# a UDP reply socket of the proxy is bound to $BL_ADDR:5201, and a sink bound there too would
# lose new streams to it.
tproxy_on() {
	if [ "$BL_TOPO" = nic ]; then
		nft -f - <<-EOF
		table inet benchlab {
		 chain prerouting {
		  type filter hook prerouting priority mangle + 1; policy accept;
		  iifname "lo" ip daddr $BL_ADDR meta l4proto { tcp, udp } th dport { 5201, 7000, 9000 } tproxy ip to :7895 meta mark set 1 accept
		 }
		 chain sink-in {
		  type filter hook prerouting priority raw; policy accept;
		  iifname != "lo" ip daddr $BL_ADDR tcp dport 5201 tcp dport set 5301
		  iifname != "lo" ip daddr $BL_ADDR udp dport 5201 udp dport set 5301
		 }
		 chain sink-out {
		  type filter hook output priority raw; policy accept;
		  oifname != "lo" ip saddr $BL_ADDR tcp sport 5301 tcp sport set 5201
		  oifname != "lo" ip saddr $BL_ADDR udp sport 5301 udp sport set 5201
		 }
		}
		EOF
		return
	fi
	nft -f - <<-'EOF'
	table inet benchlab {
	 chain prerouting {
	  type filter hook prerouting priority mangle + 1; policy accept;
	  iifname "blab-c0" fib daddr type local return
	  iifname "blab-c0" meta l4proto { tcp, udp } tproxy ip to :7895 meta mark set 1 accept
	 }
	}
	EOF
}

tproxy() {
	nft delete table inet benchlab 2>/dev/null
	[ "$1" = off ] || tproxy_on
}

waitport() {
	pid=$1 netns=$2 port=$3 proto=$4 deadline=$(($(date +%s) + $5)) t0=$6
	ss="ss"
	[ "$netns" = - ] || ss="ip netns exec $netns ss"
	while [ $(date +%s) -le $deadline ]; do
		[ -d /proc/$pid ] || { echo exited; exit 3; }
		if [ -n "$($ss -Hln$proto "sport = :$port")" ]; then
			echo $((($(date +%s%N) - t0) / 1000000))
			exit 0
		fi
		sleep 0.02
	done
	echo timeout
	exit 2
}

# The iperf3 sink on port $3 and the echo in netns $1 (- for none) at address $2.
targets() {
	ns=$1 addr=$2 sink=$3
	set -- $(start iperf3 "$BL_LOAD" $ns - iperf3 -s -B $addr -p $sink)
	(waitport $1 $ns $sink t 10 $2) > /dev/null || { echo "iperf3 sink did not start"; return 1; }
	set -- $(start echo "$BL_LOAD" $ns - python3 -I $BL_DIR/lab/agent.py serve $addr 7000 9000)
	(waitport $1 $ns 7000 t 10 $2) > /dev/null || { echo "echo server did not start"; return 1; }
}

client_up() {
	modprobe -a nft_tproxy nf_tproxy_ipv4 nft_fib_inet tls 2>/dev/null
	if [ "$BL_TOPO" = nic ]; then
		targets - $BL_ADDR 5301
		lo_rps_up
		ip rule add fwmark 1 lookup 100 pref 100
		ip route add local 0.0.0.0/0 dev lo table 100
		tproxy_on
		ports_up
		irq_up
		return
	fi
	ip netns add blab-cli
	ip link add blab-c0 type veth peer name blab-c1 netns blab-cli
	ip addr add 10.88.1.1/30 dev blab-c0
	ip link set blab-c0 up
	ip -n blab-cli addr add 10.88.1.2/30 dev blab-c1
	ip -n blab-cli link set lo up
	ip -n blab-cli link set blab-c1 up
	ip -n blab-cli route add default via 10.88.1.1
	rps blab-c0
	nsrps blab-cli blab-c1
	ip rule add fwmark 1 lookup 100 pref 100
	ip route add local 0.0.0.0/0 dev lo table 100
	tproxy_on
	ports_up
	irq_up
}

server_up() {
	modprobe -a tls 2>/dev/null
	[ "$BL_TOPO" = nic ] || veth_target
	set -- $(start tls-site "$BL_LOAD" - - python3 -I $BL_DIR/lab/agent.py tls-serve "$BL_ADDR" 8443 \
		$BL_DIR/certs/server.pem $BL_DIR/certs/server.key)
	(waitport $1 - 8443 t 10 $2) > /dev/null || { echo "TLS site did not start"; return 1; }
	ports_up
	irq_up
}

veth_target() {
	ip netns add blab-tgt
	ip link add blab-t0 type veth peer name blab-t1 netns blab-tgt
	ip addr add 10.88.2.1/30 dev blab-t0
	ip link set blab-t0 up
	ip -n blab-tgt addr add 10.88.2.2/30 dev blab-t1
	ip -n blab-tgt link set lo up
	ip -n blab-tgt link set blab-t1 up
	ip -n blab-tgt route add default via 10.88.2.1
	rps blab-t0
	nsrps blab-tgt blab-t1
	targets blab-tgt 10.88.2.2 5201
}

down() {
	for f in $RUN/*.pid; do
		[ -f "$f" ] && stop $(basename $f .pid)
	done
	for ns in blab-cli blab-tgt; do
		pids=$(ip netns pids $ns 2>/dev/null)
		[ -n "$pids" ] && kill -9 $pids
	done
	nft delete table inet benchlab 2>/dev/null
	ip rule del pref 100 fwmark 1 lookup 100 2>/dev/null
	ip route del local 0.0.0.0/0 dev lo table 100 2>/dev/null
	ip link del blab-c0 2>/dev/null
	ip link del blab-t0 2>/dev/null
	ip link del wgc0 2>/dev/null
	ip link del wgs0 2>/dev/null
	ip netns del blab-cli 2>/dev/null
	ip netns del blab-tgt 2>/dev/null
	irq_down
	ports_down
	lo_rps_down
	if [ -f $RUN/forward.saved ]; then
		cat $RUN/forward.saved > /proc/sys/net/ipv4/ip_forward
		rm -f $RUN/forward.saved
	fi
	for i in $(seq 50); do
		[ -d /sys/fs/cgroup/benchlab ] || break
		rmdir $CG /sys/fs/cgroup/benchlab 2>/dev/null
		sleep 0.1
	done
	return 0
}

status() {
	ip netns list | grep '^blab-'
	ip -br link | grep '^blab-'
	nft list tables | grep benchlab
	ip rule show pref 100
	ip route show table 100 2>/dev/null
	[ -f $RUN/irq.saved ] && echo "IRQs moved onto $BL_IRQCPUS"
	[ -f $RUN/forward.saved ] && echo "ip_forward on, was $(cat $RUN/forward.saved)"
	[ -f $RUN/ports.saved ] && echo "ports 1024-65535 and tcp_tw_reuse 1"
	[ -f $RUN/lo-rps.saved ] && echo "lo RPS on $BL_LOAD, was $(cat $RUN/lo-rps.saved)"
	ip -br link show wgc0 2>/dev/null
	ip -br link show wgs0 2>/dev/null
	[ -d $CG ] && echo "cgroup $CG, cpu.max $(cat $CG/cpu.max)"
	for f in $RUN/*.pid; do
		[ -f "$f" ] || continue
		read pid since prog < $f
		[ "$(starttime $pid)" = "$since" ] && echo "$(basename $f .pid) pid $pid $prog" \
			|| echo "$(basename $f .pid) pid $pid gone"
	done
	return 0
}

mkdir -p $RUN
cmd=$1
shift
case $cmd in
client-up) (set -e; client_up) || { down; exit 1; } ;;
server-up) (set -e; server_up) || { down; exit 1; } ;;
down) down ;;
status) status ;;
quota) quota "$@" ;;
forward) forward ;;
tproxy) tproxy "$@" ;;
waitlink) waitlink "$@" ;;
start) start "$@" ;;
waitport) waitport "$@" ;;
stop) stop "$@" ;;
*) echo "usage: $0 client-up|server-up|down|status|quota|forward|tproxy|start|waitport|waitlink|stop" >&2; exit 2 ;;
esac
