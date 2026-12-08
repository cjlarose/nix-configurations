# Hold nginx's start until `address` is assigned to an interface.
#
# A host whose nginx binds only its tailnet IP orders nginx after
# tailscaled.service, but that isn't enough: tailscaled (Type=notify) reports
# ready about 2 s before it assigns the address, so the config test in nginx's
# pre-start fails with "bind() ... (99: Cannot assign requested address)" and
# only systemd's 10 s Restart= recovers it.
#
# The wait can't live in services.nginx.preStart. nginx's unit sets
# RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX, so `ip` there can't open
# its netlink socket, never sees the address, and the loop always runs out its
# full timeout. The `+` prefix runs this one ExecStartPre without the unit's
# sandbox; nginx itself keeps it. mkBefore puts it ahead of the config test.
address:
{ pkgs, lib, ... }:
let
  wait = pkgs.writeShellScript "nginx-wait-for-${address}" ''
    for _ in $(${pkgs.coreutils}/bin/seq 60); do
      [ -n "$(${pkgs.iproute2}/bin/ip -o addr show to ${address})" ] && exit 0
      ${pkgs.coreutils}/bin/sleep 1
    done
    echo "${address} still not assigned after 60 s; starting nginx anyway" >&2
  '';
in
{
  systemd.services.nginx.serviceConfig.ExecStartPre = lib.mkBefore [ "+${wait}" ];
}
