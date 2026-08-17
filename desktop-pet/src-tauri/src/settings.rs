//! 设置文件持久化：应用配置目录 + 临时文件原子替换。
//!
//! 只读写本应用自己的 `settings.json`，损坏时回退默认值，
//! 不触碰其它应用配置。解析/序列化逻辑在 core（可离线单测）。

use std::fs;
use std::io::{self, Write};
use std::path::PathBuf;

use deepseek_pet_core::{default_settings, parse_settings, serialize_settings, UiSettings};

pub struct SettingsStore {
    path: PathBuf,
}

impl SettingsStore {
    pub fn new(config_dir: &std::path::Path) -> Self {
        Self {
            path: config_dir.join("settings.json"),
        }
    }

    pub fn path(&self) -> &std::path::Path {
        &self.path
    }

    /// 读取设置；文件缺失或损坏时回退默认值。
    pub fn load(&self) -> UiSettings {
        match fs::read_to_string(&self.path) {
            Ok(content) => parse_settings(&content).unwrap_or_else(|_| default_settings()),
            Err(error) if error.kind() == io::ErrorKind::NotFound => default_settings(),
            Err(_) => default_settings(),
        }
    }

    /// 原子替换：先写临时文件再重命名；失败时保留原文件。
    pub fn save(&self, settings: &UiSettings) -> io::Result<()> {
        if let Some(parent) = self.path.parent() {
            fs::create_dir_all(parent)?;
        }
        let temp = self.path.with_extension("json.tmp");
        let mut file = fs::File::create(&temp)?;
        file.write_all(serialize_settings(settings).as_bytes())?;
        file.sync_all()?;
        replace_file(&temp, &self.path)
    }
}

#[cfg(windows)]
fn replace_file(temp: &std::path::Path, target: &std::path::Path) -> io::Result<()> {
    use std::os::windows::ffi::OsStrExt;

    if !target.exists() {
        return fs::rename(temp, target);
    }

    #[link(name = "Kernel32")]
    extern "system" {
        fn ReplaceFileW(
            replaced_file_name: *const u16,
            replacement_file_name: *const u16,
            backup_file_name: *const u16,
            replace_flags: u32,
            exclude: *mut core::ffi::c_void,
            reserved: *mut core::ffi::c_void,
        ) -> i32;
    }

    const REPLACEFILE_WRITE_THROUGH: u32 = 0x0000_0001;
    let target_wide: Vec<u16> = target.as_os_str().encode_wide().chain(Some(0)).collect();
    let temp_wide: Vec<u16> = temp.as_os_str().encode_wide().chain(Some(0)).collect();
    let result = unsafe {
        ReplaceFileW(
            target_wide.as_ptr(),
            temp_wide.as_ptr(),
            std::ptr::null(),
            REPLACEFILE_WRITE_THROUGH,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    };
    if result == 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

#[cfg(not(windows))]
fn replace_file(temp: &std::path::Path, target: &std::path::Path) -> io::Result<()> {
    fs::rename(temp, target)
}
