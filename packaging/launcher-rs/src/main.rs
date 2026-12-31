//! VirtualLive Windows launcher.
//!
//! `VirtualLive.exe` sits in the application root (next to `app.py`) and starts
//! the bundled Python runtime as a GUI process:
//!
//! ```text
//! <exe_dir>\runtime\python\pythonw.exe  <exe_dir>\app.py  <args...>
//! ```
//!
//! * No console window (Windows GUI subsystem, `pythonw.exe`).
//! * All command-line arguments are forwarded to `app.py` (e.g. `--tab install`).
//! * Working directory is set to the application root so relative paths work.
//! * Waits for the application and returns its exit code.
//! * If `runtime\python\pythonw.exe` or `app.py` is missing, shows a native
//!   message box (user32!MessageBoxW, no external crates) and exits with 1.
//!
//! `VL_LAUNCHER_PYTHON` can override the interpreter path (development / tests).

#![windows_subsystem = "windows"]

use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::process::Command;

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[cfg(windows)]
mod win {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;

    #[link(name = "user32")]
    extern "system" {
        fn MessageBoxW(
            hwnd: *mut core::ffi::c_void,
            text: *const u16,
            caption: *const u16,
            utype: u32,
        ) -> i32;
    }

    const MB_OK: u32 = 0x0000_0000;
    const MB_ICONERROR: u32 = 0x0000_0010;
    const MB_SETFOREGROUND: u32 = 0x0001_0000;

    fn wide(s: &str) -> Vec<u16> {
        OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
    }

    /// Show a modal error dialog. The text is Russian + English because the
    /// launcher can fail before the Python app (which knows the UI language)
    /// has a chance to start.
    pub fn error(text: &str) {
        let title = wide("VirtualLive");
        let body = wide(text);
        unsafe {
            MessageBoxW(
                std::ptr::null_mut(),
                body.as_ptr(),
                title.as_ptr(),
                MB_OK | MB_ICONERROR | MB_SETFOREGROUND,
            );
        }
    }
}

fn exe_dir() -> PathBuf {
    std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf))
        .unwrap_or_else(|| PathBuf::from("."))
}

fn find_python(root: &Path) -> Option<PathBuf> {
    if let Some(env_py) = std::env::var_os("VL_LAUNCHER_PYTHON") {
        let p = PathBuf::from(env_py);
        if p.is_file() {
            return Some(p);
        }
    }
    let candidates = [
        root.join("runtime").join("python").join("pythonw.exe"),
        root.join("runtime").join("python").join("python.exe"),
    ];
    candidates.into_iter().find(|p| p.is_file())
}

fn fail(message: &str) -> ! {
    #[cfg(windows)]
    win::error(message);
    #[cfg(not(windows))]
    eprintln!("{message}");
    std::process::exit(1);
}

fn main() {
    let root = exe_dir();
    let app = root.join("app.py");

    let Some(python) = find_python(&root) else {
        fail(
            "VirtualLive: не найден встроенный Python runtime.\n\
             Ожидается: runtime\\python\\pythonw.exe рядом с VirtualLive.exe\n\n\
             VirtualLive: bundled Python runtime not found.\n\
             Expected: runtime\\python\\pythonw.exe next to VirtualLive.exe\n\n\
             Переустановите VirtualLive / Reinstall VirtualLive.",
        );
    };

    if !app.is_file() {
        fail(
            "VirtualLive: не найден app.py рядом с VirtualLive.exe.\n\
             VirtualLive: app.py not found next to VirtualLive.exe.\n\n\
             Переустановите VirtualLive / Reinstall VirtualLive.",
        );
    }

    let args: Vec<OsString> = std::env::args_os().skip(1).collect();

    let mut cmd = Command::new(&python);
    cmd.arg(&app).args(&args).current_dir(&root);
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);

    match cmd.spawn() {
        Ok(mut child) => match child.wait() {
            Ok(status) => {
                let code = status.code().unwrap_or(1);
                std::process::exit(code);
            }
            Err(err) => fail(&format!(
                "VirtualLive: ошибка ожидания приложения: {err}\nVirtualLive: failed waiting for the app: {err}"
            )),
        },
        Err(err) => fail(&format!(
            "VirtualLive: не удалось запустить {}\n{err}\n\n\
             VirtualLive: failed to start {}\n{err}",
            python.display(),
            python.display()
        )),
    }
}
