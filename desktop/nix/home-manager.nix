# Home Manager module for quotawatch: programs.quotawatch.
#
# Everything is off by default. `enable` alone installs the package and
# nothing else; `bar.enable` and `ble.enable` each add a systemd user service
# and timer (which Home Manager then starts, as it does for any timer with
# WantedBy=timers.target). The units mirror desktop/systemd/*.{service,timer};
# the comments there explain the timeout and overlap choices.
#
# No i3status option is provided: the read_file snippet is in
# desktop/README.md ("The i3status segment").
{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.programs.quotawatch;
  inherit (lib)
    mkIf
    mkMerge
    mkOption
    types
    ;
  exe = lib.getExe cfg.package;

  # The user manager's default PATH has none of the user's profiles, so the
  # `local` source would not find token-usage, nor an ssh source ssh.
  # %h and %u are systemd specifiers (home directory, user name).
  path = lib.concatStringsSep ":" [
    "%h/.bin"
    "%h/.local/bin"
    "${config.home.profileDirectory}/bin"
    "/etc/profiles/per-user/%u/bin"
    "/run/current-system/sw/bin"
    "/usr/local/bin"
    "/usr/bin"
    "/bin"
  ];

  # A source spec must survive QUOTAWATCH_SOURCES (comma separated) and a
  # systemd Environment= line (whitespace and quotes split or quote it, %
  # starts a specifier).
  badSources = lib.filter (s: builtins.match "[^,[:space:]\"'\\\\%]+" s == null) cfg.sources;

  # Runs after every bar run. A run that was killed (TimeoutStartSec or a
  # signal) never reached quotawatch's own fallback; replace the old line so
  # it does not keep looking current. Standard input is /dev/null, so the
  # `-` source fails and quotawatch writes its fallback line "quota ? ~".
  barStopPost = pkgs.writeShellScript "quotawatch-bar-stop-post" ''
    [ "''${SERVICE_RESULT:-}" = success ] && exit 0
    exec ${exe} bar --write "$1" --source - </dev/null
  '';

  bleSend = pkgs.writeShellScript "quotawatch-ble-send" ''
    set -o pipefail
    ${cfg.ble.snapshotCommand} | ${exe} ble send --source - ${
      lib.optionalString (cfg.ble.address != null) "--address ${lib.escapeShellArg cfg.ble.address}"
    }
  '';

  timer = description: unit: startup: interval: accuracy: {
    Unit.Description = description;
    Timer = {
      OnStartupSec = startup;
      OnUnitActiveSec = "${toString interval}s";
      AccuracySec = accuracy;
      Unit = unit;
    };
    Install.WantedBy = [ "timers.target" ];
  };
in
{
  options.programs.quotawatch = {
    enable = mkOption {
      type = types.bool;
      default = false;
      description = "Whether to enable quotawatch, the desktop frontends of the QuotaWatch quota service (installs the package only).";
    };

    package = mkOption {
      type = types.package;
      default = pkgs.callPackage ./package.nix { withBle = cfg.ble.enable; };
      defaultText = lib.literalExpression "pkgs.callPackage <m5>/desktop/nix/package.nix { withBle = config.programs.quotawatch.ble.enable; }";
      description = ''
        The quotawatch package. The default is built from this module's own
        source with your pkgs, and includes bleak exactly when `ble.enable`
        is set. Use `.override { withScrape = true; }` on it for the WebKit
        scraper.
      '';
    };

    sources = mkOption {
      type = types.listOf types.str;
      default = [ "local" ];
      example = [
        "ssh:framework0"
        "ssh:tower0?no-scan"
      ];
      description = ''
        Source specs for the bar service, passed as QUOTAWATCH_SOURCES
        (see desktop/README.md "Sources"): `local`, `ssh:HOST[?no-scan]`,
        `unix:PATH`, `file:PATH`. A spec may not contain a comma,
        whitespace, a quote, a backslash or `%`. Does not affect quotawatch
        run by hand, which reads its own environment.
      '';
    };

    bar = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = "Whether to enable a systemd user timer that runs `quotawatch bar --write` into $XDG_RUNTIME_DIR/quotawatch/i3status.";
      };

      interval = mkOption {
        type = types.ints.positive;
        default = 60;
        description = ''
          Seconds between bar runs, measured from the start of the previous
          one. A run takes up to about 20 s (the per-source timeout) and is
          killed after 45 s, so values below 45 make little difference.
        '';
      };
    };

    ble = {
      enable = mkOption {
        type = types.bool;
        default = false;
        description = "Whether to enable a systemd user timer that sends the quota lines to the M5 with `quotawatch ble send` (needs the quotawatch.ble module and bleak).";
      };

      address = mkOption {
        type = types.nullOr types.str;
        default = null;
        example = "AA:BB:CC:DD:EE:FF";
        description = "BLE address of the M5. null scans for the QuotaWatch service UUID on every send.";
      };

      interval = mkOption {
        type = types.ints.positive;
        default = 300;
        description = ''
          Seconds between sends. Each send scans for and connects to the
          watch, which costs its battery; quota numbers move slowly.
        '';
      };

      snapshotCommand = mkOption {
        type = types.str;
        default = "token-usage snapshot --panes";
        example = "ssh -o BatchMode=yes -o ConnectTimeout=10 framework0 token-usage snapshot --panes";
        description = ''
          Shell command (run by bash) whose standard output is one
          quota-snapshot/1 document, piped into `quotawatch ble send
          --source -`. `quotawatch snapshot` is not a valid value: it prints
          the merged view, which `ble send` rejects. `sources` is not used
          here.
        '';
      };
    };
  };

  config = mkMerge [
    {
      warnings =
        lib.optional ((cfg.bar.enable || cfg.ble.enable) && !cfg.enable)
          "programs.quotawatch.bar.enable / ble.enable have no effect unless programs.quotawatch.enable is also set.";
    }

    (mkIf cfg.enable {
      assertions = [
        {
          assertion = cfg.sources != [ ];
          message = "programs.quotawatch.sources must name at least one source (the default is [ \"local\" ]).";
        }
        {
          assertion = badSources == [ ];
          message = "programs.quotawatch.sources: these specs contain a comma, whitespace, a quote, a backslash or %: ${lib.concatStringsSep " " badSources}";
        }
      ];

      home.packages = [ cfg.package ];
    })

    (mkIf (cfg.enable && cfg.bar.enable) {
      systemd.user.services.quotawatch-bar = {
        Unit = {
          Description = "QuotaWatch i3status segment (quotawatch bar --write)";
          Documentation = "https://github.com/tedks/m5/blob/main/desktop/README.md";
        };
        Service = {
          Type = "oneshot";
          Environment = [
            "PATH=${path}"
            "QUOTAWATCH_SOURCES=${lib.concatStringsSep "," cfg.sources}"
          ];
          ExecStart = "${exe} bar --write %t/quotawatch/i3status --timeout 20";
          ExecStopPost = "${barStopPost} %t/quotawatch/i3status";
          TimeoutStartSec = 45;
          Nice = 10;
        };
      };
      systemd.user.timers.quotawatch-bar =
        timer "Refresh the QuotaWatch i3status segment" "quotawatch-bar.service" "5s"
          cfg.bar.interval
          "5s";
    })

    (mkIf (cfg.enable && cfg.ble.enable) {
      systemd.user.services.quotawatch-ble = {
        Unit = {
          Description = "QuotaWatch: send quota lines to the M5 over BLE (quotawatch ble send)";
          Documentation = "https://github.com/tedks/m5/blob/main/desktop/README.md";
        };
        Service = {
          Type = "oneshot";
          Environment = [ "PATH=${path}" ];
          ExecStart = "${bleSend}";
          TimeoutStartSec = 60;
          Nice = 10;
        };
      };
      systemd.user.timers.quotawatch-ble =
        timer "Send QuotaWatch quota lines to the M5" "quotawatch-ble.service" "30s"
          cfg.ble.interval
          "10s";
    })
  ];
}
