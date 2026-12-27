#!/usr/bin/env bash
# Is anything on the server reachable from the internet?
#   infra/aws/check_network.sh
#
# The server connects to its own public address, so the traffic leaves through the
# internet gateway and comes back through the security group like anybody else's.
# "Blocked" only means something next to a working control, so there are two: the same
# ports answer on the inside, and port 80 answers from outside once it is allowed.
set -euo pipefail
cd "$(dirname "$0")"
probe='
t=$(curl -s -X PUT http://169.254.169.254/latest/api/token -H "X-aws-ec2-metadata-token-ttl-seconds: 60")
ip=$(curl -s -H "X-aws-ec2-metadata-token: $t" http://169.254.169.254/latest/meta-data/public-ipv4)
[ "${1:-}" = ip ] && { echo "$ip"; exit; }
try() { timeout 5 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null && echo open || echo blocked; }
for port in 22 80; do echo "port $port: inside $(try 127.0.0.1 $port), from outside $(try "$ip" $port)"; done
for port in 443 7860 8080; do echo "port $port: from outside $(try "$ip" $port)"; done'
echo "== firewall closed";              ./ctl.sh run "$probe"
ip=$(./ctl.sh run "set -- ip; $probe" | tr -d '[:space:]')
./ctl.sh allow "$ip" >/dev/null; echo "== port 80 allowed for one address, the server's own"; ./ctl.sh run "$probe"
./ctl.sh deny >/dev/null;               echo "== closed again"; ./ctl.sh run "$probe"
