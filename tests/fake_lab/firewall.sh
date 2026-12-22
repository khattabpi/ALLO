#!/bin/bash
# Usage: unshare -rnmpf --mount-proc --kill-child bash tests/fake_lab/firewall.sh UE_FIREWALL_SCRIPT
# A miniature node: a UE behind "ogstun", a pod, a Service and an internet host. Prints
# "NAME open" or "NAME blocked" for each path, before and after the firewall is loaded.
set -e
[ "$$" = 1 ] || { echo "run this through unshare, see the usage line" >&2; exit 2; }
mount -t tmpfs none /run
mount -t tmpfs none /tmp
ip link set lo up
add_net() { # NAME LINK NODE_ADDRESSES... -- PEER_ADDRESSES...
    local ns=$1 link=$2 side=node; shift 2
    ip netns add "$ns"
    ip link add "$link" type veth peer name eth0 netns "$ns"
    ip -n "$ns" link set lo up; ip -n "$ns" link set eth0 up; ip link set "$link" up
    for a in "$@"; do
        if [ "$a" = -- ]; then side=peer; elif [ $side = node ]; then ip addr add "$a" dev "$link"
        else ip -n "$ns" addr add "$a" dev eth0; fi
    done
}
add_net ue ogstun 10.46.0.1/16 10.45.0.1/16 -- 10.46.0.11/16 10.45.0.11/16
add_net pod veth0 10.244.0.1/24 -- 10.244.0.5/24
add_net internet kind0 172.19.0.2/16 203.0.113.1/24 -- 172.19.0.1/16 203.0.113.9/24
ip -n ue route add default via 10.46.0.1
ip -n pod route add default via 10.244.0.1
ip -n internet route add default via 172.19.0.2
echo 1 > /proc/sys/net/ipv4/ip_forward
# What kube-proxy and the UPF add
iptables -t nat -A PREROUTING -d 10.96.0.10 -p udp --dport 27017 -j DNAT --to 10.244.0.5:27017
iptables -t nat -A POSTROUTING -s 10.46.0.0/16 ! -o ogstun -j MASQUERADE

ECHO='import select,socket,sys
socks=[]
for p in sys.argv[1:]:
    s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.setsockopt(socket.IPPROTO_IP,8,1); s.bind(("0.0.0.0",int(p))); socks.append(s)
print("ready",flush=True)
while True:
    for s in select.select(socks,[],[])[0]:
        d,anc,_,a=s.recvmsg(99,99); me=anc[0][2][4:8]
        s.sendmsg([d],[(socket.IPPROTO_IP,8,b"\0"*4+me+b"\0"*4)],0,a)'
python3 -c "$ECHO" 5060 20050 22222 8805 9100 > /tmp/n & ip netns exec pod python3 -c "$ECHO" 27017 7777 > /tmp/p &
ip netns exec internet python3 -c "$ECHO" 53 > /tmp/i & ip netns exec ue python3 -c "$ECHO" 5060 > /tmp/u &
for _ in $(seq 50); do [ "$(cat /tmp/[npiu] | wc -l)" = 4 ] && break; sleep 0.1; done

ASK='import socket,sys
s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.settimeout(0.7); s.bind((sys.argv[1],0)); s.sendto(b"x",(sys.argv[2],int(sys.argv[3])))
try: s.recv(9); print("open")
except OSError: print("blocked")'
ask() { echo "$1 $2 $(ip netns exec "$3" python3 -c "$ASK" "$4" "$5" "$6")"; }
probe() {
    ask "$1" sip ue 10.46.0.11 10.46.0.1 5060 &
    ask "$1" rtp ue 10.46.0.11 10.46.0.1 20050 &
    ask "$1" internet ue 10.46.0.11 203.0.113.9 53 &
    ask "$1" sip-from-internet-dnn ue 10.45.0.11 10.46.0.1 5060 &
    ask "$1" rtpengine-control ue 10.46.0.11 10.46.0.1 22222 &
    ask "$1" pfcp ue 10.46.0.11 172.19.0.2 8805 &
    ask "$1" exporter ue 10.46.0.11 10.46.0.1 9100 &
    ask "$1" pod ue 10.46.0.11 10.244.0.5 27017 &
    ask "$1" service ue 10.46.0.11 10.96.0.10 27017 &
    ask "$1" host ue 10.46.0.11 172.19.0.1 53 &
    ask "$1" gnb-side-to-pod internet 172.19.0.1 10.244.0.5 7777 &
    ( ip netns exec ue ping -c 1 -W 1 10.46.0.1 >/dev/null && echo "$1 ping open" || echo "$1 ping blocked" ) &
    python3 -c "$ASK" 10.46.0.1 10.46.0.11 5060 | sed "s/^/$1 invite-to-ue /" &
    wait $(jobs -p | tail -n +5)
}
probe before
iptables -t mangle -N ALLO-UE-NODE   # what a run that was killed too early leaves behind
bash "$1"
bash "$1"   # a restarted UPF runs it again
probe after
echo "rules $(iptables -t mangle -S | grep -c ALLO-UE)"
