# Conduit -- NixOS module
#
# Exposes services.conduit.* options. Mirrors the Puppetry module
# pattern:
#
#   imports = [ inputs.conduit.nixosModules.default ];
#   services.conduit = {
#     enable = true;
#     user = "yourusername";
#   };
#
# Then: sudo nixos-rebuild switch, log out and back in, and either run
# `conduit` or find "Conduit" in your app launcher/search menu.
#
# Requires services.pipewire.enable = true (with pulse.enable = true)
# already set elsewhere in your config -- this module only *adds* two
# virtual devices on top of an existing PipeWire setup, it doesn't set
# one up from scratch.

{ config, lib, pkgs, ... }:

let
  cfg = config.services.conduit;

  # The daemon only needs the stdlib (it shells out to pw-dump / pw-link /
  # wpctl / pw-cli), so a bare python3 runs it; the GUI's PySide6 lives in the
  # package's own wrapper (package.nix).
  daemonPython = pkgs.python3;
  conduitPkg = pkgs.callPackage ./package.nix { };

  conduitDesktopItem = pkgs.makeDesktopItem {
    name = "conduit";
    exec = "conduit";
    icon = "conduit";
    desktopName = "Conduit";
    comment = "Route apps, mics and speakers through PipeWire";
    categories = [ "AudioVideo" "Audio" ];
  };

  # Noise suppression processors are created fully on-demand by the
  # daemon (spawned as small dedicated `pipewire -c <config>`
  # subprocesses, one per thing actually using noise suppression --
  # see conduit_daemon.py's NOISE SUPPRESSION section for why this is
  # safer to do dynamically than trying to load a filter-chain module
  # into the running server, and why a static pool was the wrong call).
  # All this option needs to provide statically is the one thing the
  # daemon can't discover on its own: where the RNNoise LADSPA plugin
  # actually lives in the Nix store.
  rnnoiseLadspaPath = "${pkgs.rnnoise-plugin.ladspa}/lib/ladspa/librnnoise_ladspa.so";
  # DeepFilterNet's LADSPA plugin (nixpkgs' deepfilternet packages only the plugin). nixpkgs
  # builds it with its default feature, which compiles in the low-latency DeepFilterNet3 model
  # (DeepFilterNet3_ll); the model can't be picked at runtime, so the full DeepFilterNet3 model
  # is a second build with that feature off. Same source and Cargo.lock, so the vendored
  # crates (cargoHash) are unchanged -- only the plugin itself compiles locally.
  deepfilterLadspaPath = "${pkgs.deepfilternet}/lib/ladspa/libdeep_filter_ladspa.so";
  deepfilterFull = pkgs.deepfilternet.overrideAttrs (_: {
    buildNoDefaultFeatures = true;
    cargoBuildNoDefaultFeatures = true;
    checkNoDefaultFeatures = true;
    cargoCheckNoDefaultFeatures = true;
    doCheck = false;
  });
  deepfilterFullLadspaPath = "${deepfilterFull}/lib/ladspa/libdeep_filter_ladspa.so";
  dfCfg = cfg.noiseSuppression.deepFilterNet;
  # The loudness limiter: swh-plugins' Fast Lookahead Limiter (5 ms lookahead), always
  # available -- it's only started for a device whose Loudness Limit is turned on.
  limiterLadspaPath = "${pkgs.ladspaPlugins}/lib/ladspa/fast_lookahead_limiter_1913.so";
  # ...and its "elastic" style: the same package's SC4 compressor
  compressorLadspaPath = "${pkgs.ladspaPlugins}/lib/ladspa/sc4_1882.so";
  # DPDFNet: no plugin exists, conduit_dpdfnet.py runs its ONNX model between pw-record and
  # pw-play, in this Python. The model (a few MB) is downloaded once at first use.
  dpCfg = cfg.noiseSuppression.dpdfnet;
  dpdfnetPython = pkgs.python3.withPackages (ps: [ ps.numpy ps.onnxruntime ]);

in
{
  options.services.conduit = {
    enable = lib.mkEnableOption "the Conduit virtual mic/speaker router and its Qt editor";

    user = lib.mkOption {
      type = lib.types.str;
      example = "max";
      description = ''
        Username the per-user systemd service runs for -- i.e. whose
        PipeWire session Conduit manages. Should be the user who logs
        into the graphical session.
      '';
    };

    audio = {
      resampleQuality = lib.mkOption {
        type = lib.types.nullOr (lib.types.ints.between 0 14);
        default = 10;
        example = 14;
        description = ''
          PipeWire's resampler quality for app streams (0-14; PipeWire's own default is 4).
          Music that isn't at the graph's rate (a 44.1 kHz or 96 kHz lossless file, with the
          graph at 48 kHz) is converted once, when it enters PipeWire; at 4 that conversion is
          slightly lossy-sounding, at 10 it's transparent, for a few percent more CPU per stream.
          null leaves PipeWire's setting alone. Your own services.pipewire.extraConfig
          drop-ins still win (these are installed first).
        '';
      };
      lockRate = lib.mkOption {
        type = lib.types.nullOr lib.types.int;
        default = 48000;
        description = ''
          Keep PipeWire's graph at this one sample rate (default.clock.rate and
          default.clock.allowed-rates). When the graph is allowed to switch rates to follow
          the music, every switch reopens the sound card and restarts each filter (EQ,
          limiter) on the way -- an audible pop at each track with a different rate. Locked,
          those tracks are resampled instead (see resampleQuality). null leaves PipeWire's
          setting alone (e.g. to keep bit-perfect rate switching, pops and all).
        '';
      };
    };

    hearing.enable = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        The "Headphone Level" Plasma widget (Add Widgets > Headphone Level, or the system
        tray) and conduit-hearing, the user service that measures what reaches your
        headphones: a live estimated dB level, OK / Loud, the 7-day average and the share of
        the weekly allowance (80 dB(A) for 40 h), like iOS's hearing features. It taps each
        headphone output passively, so with nothing playing it does nothing. Its "Reduce Loud
        Audio" switch is Conduit's loudness limiter (also in the app: right-click the Virtual
        Speaker > Loudness Limit), which works with or without this.
      '';
    };

    noiseSuppression = {
      enable = lib.mkEnableOption ''
        the Noise Suppression option in the Virtual Mic / Custom Conduit
        popups. RNNoise (nixpkgs' rnnoise-plugin) and DeepFilterNet
        (nixpkgs' deepfilternet) are pulled in automatically, DPDFNet too
        unless noiseSuppression.dpdfnet.enable is turned off; WebRTC noise suppression rides on PipeWire's own
        echo-cancel module and needs no extra package, but see the
        README for why it's the weaker of the two. Both are created
        fully on-demand by the daemon -- nothing extra exists in your
        PipeWire graph until you actually pick a method for something,
        and it's torn down again the moment you pick None or remove
        whatever was using it.
      '';

      deepFilterNet = {
        model = lib.mkOption {
          type = lib.types.enum [ "low-latency" "full" ];
          default = "low-latency";
          description = ''
            The DeepFilterNet3 model devices use unless one is picked for them in the app
            (right-click a mic > DeepFilterNet Model). "low-latency" is nixpkgs' build
            (DeepFilterNet3_ll: less delay, very slightly less clean); "full" is DeepFilterNet3
            (a bit cleaner, about 40 ms more delay) and builds the full-model plugin.
          '';
        };
        buildFullModel = lib.mkOption {
          type = lib.types.bool;
          default = dfCfg.model == "full";
          defaultText = lib.literalExpression ''config.services.conduit.noiseSuppression.deepFilterNet.model == "full"'';
          description = ''
            Build the full DeepFilterNet3 plugin so the full model can be picked per device in
            the app. It isn't in the binary cache: the first rebuild compiles it (Rust, a few
            minutes).
          '';
        };
      };

      dpdfnet = {
        enable = lib.mkOption {
          type = lib.types.bool;
          default = true;
          description = ''
            Offer DPDFNet (Ceva's DeepFilterNet2 + dual-path RNN models, experimental) as a
            noise suppression method. Pulls in Python with numpy and onnxruntime; the chosen
            model is downloaded from HuggingFace (Ceva-IP/DPDFNet) into ~/.cache/conduit/dpdfnet
            the first time it's used.
          '';
        };
        model = lib.mkOption {
          type = lib.types.enum [ "dpdfnet2" "dpdfnet8" ];
          default = "dpdfnet2";
          description = ''
            The DPDFNet model devices use unless one is picked for them in the app. Both are
            the 48 kHz builds; dpdfnet8 is the best and takes about three times the CPU.
          '';
        };
      };
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [{
      assertion = config.services.pipewire.enable;
      message = "services.conduit requires services.pipewire.enable = true";
    }];

    # Two static virtual devices, declared once here rather than
    # created dynamically by the daemon -- this way they exist the
    # instant PipeWire starts (survives the daemon crashing/restarting)
    # and their node.name is guaranteed stable across boots, which the
    # daemon and GUI both rely on to find them again. Both are built
    # from the same "adapter + support.null-audio-sink" factory, which
    # is the standard PipeWire building block for virtual devices --
    # media.class alone decides whether a given instance behaves as a
    # sink or as a source.
    #
    # This has to go through services.pipewire.extraConfig.pipewire
    # (real Nix attrs, which nixpkgs serializes into a drop-in file
    # under /etc/pipewire/pipewire.conf.d/ itself) rather than writing
    # environment.etc."pipewire/..." directly -- recent nixpkgs added
    # an assertion that blocks the latter.
    #
    # conduit_virtual_speaker: media.class = Audio/Sink. A plain null
    # sink -- apps play into it, and its monitor ports (which pw-dump
    # reports as this same node's output ports) are what the daemon
    # links out to your real speakers.
    #
    # conduit_virtual_mic: media.class = Audio/Source/Virtual. This is
    # the one-node "microphone proxy" pattern (documented on the NixOS
    # and Arch wikis) -- internally it has input ports just like a
    # sink, which is what real mics get linked into, but because its
    # media class is Audio/Source/Virtual it shows up as a normal,
    # selectable recording device in Discord/OBS/etc. No separate
    # loopback pair needed.
    # sample rate + resampler (installed before the user's own drop-ins, which override them)
    services.pipewire.extraConfig.pipewire."05-conduit-rate" = lib.mkIf (cfg.audio.lockRate != null) {
      "context.properties" = {
        "default.clock.rate" = cfg.audio.lockRate;
        "default.clock.allowed-rates" = [ cfg.audio.lockRate ];
      };
    };
    services.pipewire.extraConfig.client."05-conduit-resample" = lib.mkIf (cfg.audio.resampleQuality != null) {
      "stream.properties"."resample.quality" = cfg.audio.resampleQuality;
    };
    services.pipewire.extraConfig.pipewire-pulse."05-conduit-resample" = lib.mkIf (cfg.audio.resampleQuality != null) {
      "stream.properties"."resample.quality" = cfg.audio.resampleQuality;
    };

    services.pipewire.extraConfig.pipewire."10-conduit-virtual-devices" = {
      "context.objects" = [
        {
          factory = "adapter";
          args = {
            "factory.name" = "support.null-audio-sink";
            "node.name" = "conduit_virtual_speaker";
            "node.description" = "Conduit Virtual Speaker";
            "media.class" = "Audio/Sink";
            "audio.position" = [ "FL" "FR" ];
            "monitor.channel-volumes" = true;
          };
        }
        {
          factory = "adapter";
          args = {
            "factory.name" = "support.null-audio-sink";
            "node.name" = "conduit_virtual_mic";
            "node.description" = "Conduit Virtual Mic";
            "media.class" = "Audio/Source/Virtual";
            "audio.position" = [ "FL" "FR" ];
            "monitor.channel-volumes" = true;
          };
        }
      ];
    };

    # Only declared when explicitly opted into -- pulls in the
    # rnnoise-plugin package the daemon needs at runtime to spawn
    # RNNoise instances on demand. No PipeWire config is declared here
    # at all: unlike the two fixed virtual devices above, noise
    # suppression has nothing statically present -- see
    # conduit_daemon.py's NOISE SUPPRESSION section.

    # Everything runs from the package's store path (so a rebuild can't leave
    # a stale copy behind); /etc/conduit is only a convenience symlink to it.
    # state.json / layout.json in ~/.config/conduit are untouched by rebuilds.
    environment.etc."conduit".source = "${conduitPkg}/share/conduit";

    # Plasma finds widgets in share/plasma/plasmoids on XDG_DATA_DIRS
    environment.pathsToLink = lib.mkIf cfg.hearing.enable [ "/share/plasma" ];

    environment.systemPackages = [
      conduitPkg
      conduitDesktopItem
      pkgs.pipewire   # pw-dump / pw-link on PATH for manual debugging
      pkgs.wireplumber # wpctl likewise
    ];

    # Runs as a per-user service, same lifetime reasoning as Puppetry:
    # starts with the login session and dies with it, since it only
    # needs to exist while someone's actually using audio. wantedBy
    # default.target means it comes up fresh on every login/boot and
    # re-applies state.json from scratch -- that's the "reapply every
    # boot" half of the persistence story; wireplumber's own default
    # sink/source memory covers the rest between the two.
    #
    # KillMode = "control-group" matters specifically for noise
    # suppression: the daemon spawns small dedicated `pipewire -c
    # <config>` helper processes on demand (its own children), and
    # without control-group kill mode, stopping/restarting this service
    # would leave those orphaned and running instead of cleaning them
    # up -- exactly the kind of leak the on-demand design is meant to
    # avoid.
    systemd.user.services.conduit-daemon = {
      description = "Conduit virtual mic/speaker router";
      wantedBy = [ "default.target" ];
      path = [ pkgs.pipewire pkgs.wireplumber ];
      serviceConfig = {
        ExecStart = "${daemonPython}/bin/python3 ${conduitPkg}/share/conduit/conduit_daemon.py";
        Restart = "on-failure";
        RestartSec = 2;
        KillMode = "control-group";
        Environment = [
          "PYTHONUNBUFFERED=1"
          "PYTHONDONTWRITEBYTECODE=1"
          "CONDUIT_LIMITER_LADSPA_PATH=${limiterLadspaPath}"
          "CONDUIT_COMPRESSOR_LADSPA_PATH=${compressorLadspaPath}"
        ] ++ lib.optionals cfg.noiseSuppression.enable [
          "CONDUIT_RNNOISE_LADSPA_PATH=${rnnoiseLadspaPath}"
          "CONDUIT_DEEPFILTER_LADSPA_PATH=${deepfilterLadspaPath}"
          "CONDUIT_DEEPFILTER_MODEL=${dfCfg.model}"
        ] ++ lib.optionals (cfg.noiseSuppression.enable && (dfCfg.buildFullModel || dfCfg.model == "full")) [
          "CONDUIT_DEEPFILTER_FULL_LADSPA_PATH=${deepfilterFullLadspaPath}"
        ] ++ lib.optionals (cfg.noiseSuppression.enable && dpCfg.enable) [
          "CONDUIT_DPDFNET_PYTHON=${dpdfnetPython}/bin/python3"
          "CONDUIT_DPDFNET_MODEL=${dpCfg.model}"
        ];
      };
    };

    # Headphone Level: measures what reaches your headphones for the Plasma widget (see
    # conduit_hearing.py). Its pw-record taps die with it (PR_SET_PDEATHSIG + control-group).
    systemd.user.services.conduit-hearing = lib.mkIf cfg.hearing.enable {
      description = "Conduit headphone level and exposure";
      wantedBy = [ "default.target" ];
      after = [ "pipewire.service" ];
      path = [ pkgs.pipewire pkgs.wireplumber pkgs.libnotify ];
      serviceConfig = {
        ExecStart = "${conduitPkg}/bin/conduit-hearing run";
        Restart = "on-failure";
        RestartSec = 3;
        KillMode = "control-group";
        Nice = 5;
        Environment = [ "PYTHONUNBUFFERED=1" "PYTHONDONTWRITEBYTECODE=1" ];
      };
    };
  };
}
