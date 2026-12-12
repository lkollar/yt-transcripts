{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.yt-transcripts;
  port = toString cfg.port;
  codex = builtins.elem "codex" cfg.providers;
  claude = builtins.elem "claude" cfg.providers;
  # systemd expands % specifiers and $ variables even inside quotes
  arg = s: lib.escapeShellArg (lib.replaceStrings [ "%" "$" ] [ "%%" "$$" ] s);
in
{
  options.services.yt-transcripts = {
    enable = lib.mkEnableOption "YouTube report web UI";
    user = lib.mkOption {
      type = lib.types.str;
      description = "User owning the selected CLI logins.";
    };
    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ../default.nix { };
    };
    providers = lib.mkOption {
      type = lib.types.nonEmptyListOf (
        lib.types.enum [
          "codex"
          "claude"
        ]
      );
      default = [ "codex" ];
      description = "Report providers offered in the UI. The first is the default.";
    };
    codexPackage = lib.mkOption {
      type = lib.types.package;
      default = pkgs.codex;
    };
    claudePackage = lib.mkOption {
      type = lib.types.package;
      default = pkgs.claude-code;
    };
    model = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Model override for the first provider only.";
    };
    port = lib.mkOption {
      type = lib.types.port;
      default = 8765;
      description = "Port on 127.0.0.1. The UI has no login: expose it privately.";
    };
    kindle = {
      to = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Send to Kindle address; null disables sending.";
      };
      from = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Sender, which must be on the Kindle account's approved list.";
      };
      smtpHost = lib.mkOption {
        type = lib.types.str;
        default = "localhost";
        description = "SMTP relay accepting mail without authentication.";
      };
      smtpPort = lib.mkOption {
        type = lib.types.port;
        default = 25;
      };
    };
  };
  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = builtins.hasAttr cfg.user config.users.users;
        message = "yt-transcripts.user must name an existing user";
      }
      {
        assertion = (cfg.kindle.to == null) == (cfg.kindle.from == null);
        message = "yt-transcripts.kindle.to and kindle.from go together";
      }
    ];
    users.users.${cfg.user}.linger = true;
    systemd.user.services.yt-transcripts = {
      description = "YouTube report web UI";
      wantedBy = [ "default.target" ];
      unitConfig.ConditionUser = cfg.user;
      path = [
        # yt-dlp needs a JS runtime to solve YouTube player challenges.
        pkgs.nodejs
      ]
      ++ lib.optional codex cfg.codexPackage
      ++ lib.optional claude cfg.claudePackage;
      environment.PYTHONUNBUFFERED = "1";
      serviceConfig = {
        Type = "simple";
        ExecStart = lib.concatStringsSep " " (
          [
            "${cfg.package}/bin/yt-report-web"
            "--port ${port}"
            "--out-dir %S/yt-transcripts/reports"
          ]
          ++ map (provider: "--provider ${provider}") cfg.providers
          ++ lib.optional (cfg.model != null) "--model ${arg cfg.model}"
          ++ lib.optionals (cfg.kindle.to != null) [
            "--kindle-to ${arg cfg.kindle.to}"
            "--kindle-from ${arg cfg.kindle.from}"
            "--smtp-host ${arg cfg.kindle.smtpHost}"
            "--smtp-port ${toString cfg.kindle.smtpPort}"
          ]
        );
        StateDirectory = "yt-transcripts";
        StateDirectoryMode = "0700";
        Restart = "on-failure";
        RestartSec = 10;
        TimeoutStopSec = 15;
        KillMode = "control-group";
        UMask = "0077";
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = "read-only";
        ReadWritePaths = [
          "-%h/.cache"
        ]
        ++ lib.optional codex "-%h/.codex"
        ++ lib.optionals claude [
          "-%h/.claude"
          "-%h/.claude.json"
        ];
        RestrictAddressFamilies = [
          "AF_UNIX"
          "AF_INET"
          "AF_INET6"
        ];
      };
    };
  };
}
