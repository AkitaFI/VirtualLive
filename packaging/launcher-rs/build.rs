//! Embed assets/virtuallive.ico into the Windows launcher executable.
//!
//! Runs only for Windows targets. `winresource` uses the resource compiler
//! (rc.exe, available in MSVC / Windows SDK on GitHub-hosted runners and on
//! developer machines with Visual Studio Build Tools). If the toolchain is not
//! available the icon is silently skipped — the launcher still works and the
//! desktop/Start-menu shortcuts use the .ico directly via the installer.
use std::path::Path;

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=../../assets/virtuallive.ico");
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") {
        return;
    }
    let icon = Path::new("../../assets/virtuallive.ico");
    if !icon.is_file() {
        println!("cargo:warning=assets/virtuallive.ico not found; building launcher without icon");
        return;
    }
    let mut res = winresource::WindowsResource::new();
    res.set_icon(icon.to_str().unwrap_or("../../assets/virtuallive.ico"));
    // Keep the launcher DPI-aware so the message box renders crisply.
    res.set_manifest(
        r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <assemblyIdentity type="win32" name="VirtualLive.Launcher" version="1.0.0.0" processorArchitecture="amd64"/>
  <application xmlns="urn:schemas-microsoft-com:asm.v3">
    <windowsSettings>
      <dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true</dpiAware>
      <dpiAwareness xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">PerMonitorV2</dpiAwareness>
    </windowsSettings>
  </application>
</assembly>"#,
    );
    if let Err(err) = res.compile() {
        println!("cargo:warning=could not embed launcher icon/manifest: {err}");
    }
}
