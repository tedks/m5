# The quotawatch desktop tool. Called from the repository's flake.nix and,
# with the user's own pkgs, from home-manager.nix.
#
#   pkgs.callPackage ./package.nix { }                    # core, standard library only
#   (pkgs.callPackage ./package.nix { }).override { withBle = true; }
#
# withBle adds bleak, which `quotawatch ble send` imports lazily.
# withScrape adds PyGObject and the WebKitGTK 4.1 typelibs, and wraps the
# program with the GI/GTK environment (GI_TYPELIB_PATH etc.) that
# `quotawatch scrape` needs to open its WebKit view. Both are off by default
# and neither changes the core commands.
{
  lib,
  python3Packages,
  withBle ? false,
  withScrape ? false,
  gobject-introspection,
  wrapGAppsHook3,
  gtk3,
  webkitgtk_4_1,
  glib-networking,
  # The build source: desktop/ plus the Android scraper fixtures. The scrape
  # tests (sibling branch qd-scrape) read
  # companion/app/src/test/resources/fixtures/ relative to desktop/, so the
  # check phase needs both directories in one tree. A fileset keeps every
  # other part of the repository (Android build outputs, firmware) out of
  # the source, so unrelated edits do not rebuild this package.
  # (Not named `src`: callPackage would fill that from pkgs.src.)
  quotawatchSrc ? lib.fileset.toSource {
    root = ../..;
    fileset = lib.fileset.unions [
      ../../desktop
      ../../companion/app/src/test/resources/fixtures
    ];
  },
}:

python3Packages.buildPythonApplication {
  pname = "quotawatch";
  version = "0.1.0";
  pyproject = true;

  src = quotawatchSrc;
  # toSource names its output "source"; build from desktop/ inside it, so
  # ../companion/... from the build directory is the fixtures directory.
  sourceRoot = "source/desktop";

  build-system = [ python3Packages.setuptools ];

  dependencies =
    lib.optionals withBle [ python3Packages.bleak ]
    ++ lib.optionals withScrape [ python3Packages.pygobject3 ];

  nativeBuildInputs = lib.optionals withScrape [
    gobject-introspection
    wrapGAppsHook3
  ];
  # The typelibs and GIO modules the wrapper puts on the program's path.
  # glib-networking provides TLS for WebKit's network process.
  buildInputs = lib.optionals withScrape [
    gtk3
    webkitgtk_4_1
    glib-networking
  ];

  # Python applications are already wrapped by makeWrapper; hand the GApps
  # arguments to that wrapper instead of wrapping a second time.
  dontWrapGApps = withScrape;
  preFixup = lib.optionalString withScrape ''
    makeWrapperArgs+=("''${gappsWrapperArgs[@]}")
  '';

  # The repository's unit tests, against the source tree (the same command
  # as in desktop/README.md). They need no network, ssh or display; tests
  # that need an optional dependency skip themselves when it is absent.
  checkPhase = ''
    runHook preCheck
    PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests
    runHook postCheck
  '';

  pythonImportsCheck = [ "quotawatch.cli" ];

  meta = {
    description = "Linux frontends of the QuotaWatch quota service (i3 bar segment, terminal board, M5 over BLE)";
    homepage = "https://github.com/tedks/m5";
    license = lib.licenses.mit;
    mainProgram = "quotawatch";
    platforms = lib.platforms.linux;
  };
}
