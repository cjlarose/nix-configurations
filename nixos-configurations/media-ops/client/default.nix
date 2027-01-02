# media-request, the client for the media-ops API, built for one caller.
# Miffy's build passes the channel she serves; Claude Code's the claude-code
# token's path and whom it files for. See media-request.py.
{ pkgs, channel ? "", tokenFile ? "", requester ? "" }:

pkgs.writers.writePython3Bin "media-request" {
  flakeIgnore = [ "E501" ];
} (builtins.replaceStrings
  [ "@channel@" "@tokenFile@" "@requester@" ]
  [ channel tokenFile requester ]
  (builtins.readFile ./media-request.py))
