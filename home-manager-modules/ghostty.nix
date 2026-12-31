{ lib, ... }:
{
  programs.ghostty = {
    enable = true;
    # Config only by default: on macOS the app is installed outside nix. A
    # Linux desktop sets this to pkgs.ghostty.
    package = lib.mkDefault null;
    settings = {
      mouse-hide-while-typing = true;
      keybind = "shift+enter=text:\\n";
    };
  };
}
