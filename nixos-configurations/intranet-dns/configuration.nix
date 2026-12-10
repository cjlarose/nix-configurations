{ pkgs, sharedOverlays, stateVersion, system, additionalPackages, ... }:

let
  cjlaroseHosts = pkgs.runCommand "cjlarose-intranet-hosts" { } ''
    ${pkgs.gawk}/bin/awk '
      $1 !~ /^#/ {
        for (i = 2; i <= NF; i++) {
          if ($i ~ /\.cjlarose\.dev$/) print $1, $i;
        }
      }
    ' ${additionalPackages.${system}.intranetHosts}/hosts > "$out"
  '';
in
{
  networking = {
    hostName = "intranet-dns";
    useNetworkd = true;
    firewall = {
      enable = true;
      interfaces.tailscale0 = {
        allowedTCPPorts = [ 53 ];
        allowedUDPPorts = [ 53 ];
      };
    };
  };

  systemd.network = {
    enable = true;
    networks."20-lan" = {
      matchConfig.MACAddress = "02:00:00:00:00:05";
      networkConfig = {
        Address = [ "10.0.0.6/24" ];
        Gateway = "10.0.0.1";
      };
    };
  };

  users = {
    mutableUsers = false;
    # No account has a password or SSH key: there is no sshd, and the guest is
    # changed only by restarting it from the host. Without this, mutableUsers =
    # false fails the assertion that some account can log in.
    allowNoPasswordLogin = true;
  };

  system.stateVersion = stateVersion;
  nixpkgs.overlays = sharedOverlays;

  services.tailscale = {
    enable = true;
    authKeyFile = "/persistence/secrets/tailscale-auth-key";
    extraUpFlags = [ "--accept-dns=false" ];
    openFirewall = true;
    # Its own port, forwarded from the host like the other guests' 41642-41645,
    # so peers outside can reach it directly instead of through a DERP relay.
    port = 41646;
  };

  services.dnsmasq = {
    enable = true;
    resolveLocalQueries = false;
    settings = {
      addn-hosts = "${cjlaroseHosts}";
      bind-dynamic = true;
      interface = [ "tailscale0" ];
      local = [ "/cjlarose.dev/" ];
      no-hosts = true;
      no-resolv = true;
      server = [ ];
    };
  };

  systemd.services.dnsmasq = {
    after = [ "tailscaled-autoconnect.service" ];
    requires = [ "tailscaled-autoconnect.service" ];
  };
}
