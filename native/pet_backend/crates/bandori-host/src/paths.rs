use anyhow::{bail, Context, Result};
use fs2::FileExt;
use std::{
    env,
    ffi::OsString,
    fs::{self, File},
    path::{Path, PathBuf},
    process::Command,
};

pub fn nonce() -> Result<String> {
    let mut bytes = [0; 16];
    getrandom::fill(&mut bytes).map_err(|_| anyhow::anyhow!("OS random source unavailable"))?;
    Ok(format!("{:032x}", u128::from_ne_bytes(bytes)))
}

pub struct Install {
    pub root: PathBuf,
    pub data: PathBuf,
    pub session: String,
    pub paths: [PathBuf; 4],
    pub safe: bool,
    pub debug: bool,
    pub stdio: bool,
    pub settings: bool,
    pub chat: bool,
    pub tray: bool,
    pub dev: bool,
    _instance: File,
}

fn absolute(path: &Path) -> Result<PathBuf> {
    // Keep normal drive paths for Python, native libraries and saved manifests.
    Ok(std::path::absolute(path)?)
}

fn default_data_dir(root: &Path, dev: bool) -> Result<PathBuf> {
    if dev || cfg!(windows) {
        return Ok(root.to_owned());
    }
    #[cfg(target_os = "macos")]
    return Ok(
        PathBuf::from(env::var_os("HOME").context("HOME unavailable")?)
            .join("Library/Application Support/BandoriPet"),
    );
    #[cfg(target_os = "linux")]
    {
        // Portable builds keep the original data layout. For read-only system
        // installations use XDG without silently discarding a previous config.
        if root.join("config.json").is_file()
            || root.join("data.db").is_file()
            || fs::create_dir_all(root.join(".runtime")).is_ok()
        {
            return Ok(root.to_owned());
        }
        let xdg = env::var_os("XDG_DATA_HOME")
            .map(PathBuf::from)
            .filter(|p| p.is_absolute())
            .or_else(|| env::var_os("HOME").map(|h| PathBuf::from(h).join(".local/share")))
            .context("data directory unavailable")?;
        Ok(xdg.join("BandoriPet"))
    }
    #[cfg(not(any(target_os = "macos", target_os = "linux")))]
    Ok(root.to_owned())
}

impl Install {
    pub fn discover() -> Result<Option<Self>> {
        let exe = env::current_exe()?;
        let bin = exe.parent().context("missing installation directory")?;
        let mut root = env::var_os("BANDORI_PET_ROOT").map(PathBuf::from);
        let mut data = env::var_os("BANDORI_PET_DATA_DIR").map(PathBuf::from);
        let mut debug = false;
        let mut safe = env::var_os("BANDORI_PLUGIN_SAFE_MODE").as_deref() == Some("1".as_ref());
        let (mut stdio, mut settings, mut chat, mut tray) = (false, false, false, true);
        let mut args = env::args_os().skip(1);
        while let Some(arg) = args.next() {
            match arg.to_str() {
                Some("--root") => {
                    root = Some(args.next().context("expected resource directory")?.into())
                }
                Some("--data-dir") => {
                    data = Some(args.next().context("expected data directory")?.into())
                }
                Some("--safe-mode") => safe = true,
                Some("--debug") => debug = true,
                Some("--stdio") => stdio = true,
                Some("--no-tray") => tray = false,
                Some("--settings") => settings = true,
                Some("--chat") => chat = true,
                Some("--version" | "-V") => {
                    println!("BandoriPet {}", env!("CARGO_PKG_VERSION"));
                    return Ok(None);
                }
                Some("--help" | "-h") => {
                    println!("BandoriPet [--root DIR] [--data-dir DIR] [--safe-mode] [--debug] [--settings] [--chat] [--stdio] [--no-tray]");
                    return Ok(None);
                }
                _ => bail!("unknown option {}", arg.to_string_lossy()),
            }
        }
        let root = absolute(&root.unwrap_or_else(|| {
            bin.ancestors()
                .find(|p| p.join("outfit.json").is_file() && p.join("lang").is_dir())
                .unwrap_or(bin)
                .to_owned()
        }))?;
        if !root.is_dir() {
            bail!("installation root is unavailable")
        }
        let dev = root.join("settings_process.py").is_file()
            && !root
                .join(format!("settings_process{}", env::consts::EXE_SUFFIX))
                .is_file();
        let data = absolute(&match data {
            Some(data) => data,
            None => default_data_dir(&root, dev)?,
        })?;
        fs::create_dir_all(data.join(".runtime"))?;
        let instance = File::options()
            .create(true)
            .truncate(false)
            .write(true)
            .read(true)
            .open(data.join(".runtime/host.lock"))?;
        FileExt::try_lock_exclusive(&instance)
            .context("BandoriPet is already running or data directory is locked")?;
        let session = env::var("BANDORI_PET_IPC_SERVER_NAME")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or(format!("BandoriPet-{}-{}", std::process::id(), nonce()?));
        let paths = pet_ipc::paths::main_queue_paths(&session)?;
        Ok(Some(Self {
            root,
            data,
            session,
            paths,
            safe,
            debug,
            stdio,
            settings,
            chat,
            tray,
            dev,
            _instance: instance,
        }))
    }

    /// Recovery starts in the installation directory. Resolve paths here,
    /// before the current working directory or the invocation can change.
    /// One-shot window requests and diagnostic pipe ownership never transfer.
    pub fn restart_args(&self) -> Vec<OsString> {
        let mut args = vec![
            "--root".into(),
            self.root.as_os_str().to_owned(),
            "--data-dir".into(),
            self.data.as_os_str().to_owned(),
        ];
        for (enabled, flag) in [
            (self.safe, "--safe-mode"),
            (self.debug, "--debug"),
            (!self.tray, "--no-tray"),
        ] {
            if enabled {
                args.push(flag.into());
            }
        }
        args
    }

    pub fn executable(&self, name: &str) -> Result<PathBuf> {
        let (key, workspace) = match name {
            "bandori-pet-native" => ("BANDORI_PET_NATIVE", "pet_backend"),
            "bandori-chat" => ("BANDORI_RUST_CHAT_EXE", "chat"),
            "bandori-radial" => ("BANDORI_RUST_RADIAL_EXE", "chat"),
            "bandori-lua-worker" => ("BANDORI_LUA_WORKER", "pet_backend"),
            _ => ("BANDORI_WASM_WORKER", "pet_backend"),
        };
        let suffix = env::consts::EXE_SUFFIX;
        let filename = format!("{name}{suffix}");
        let packaged = self.root.join(if name == "bandori-chat" {
            format!("chat_process{suffix}")
        } else {
            filename.clone()
        });
        if packaged.is_file() {
            return Ok(packaged);
        }
        if self.dev {
            if let Some(file) = env::var_os(key) {
                let p = absolute(Path::new(&file))?;
                if p.is_file() {
                    return Ok(p);
                }
                bail!("invalid {key}")
            }
            let target = env::var_os("CARGO_TARGET_DIR")
                .map(PathBuf::from)
                .unwrap_or_else(|| self.root.join("native").join(workspace).join("target"));
            for profile in if cfg!(debug_assertions) {
                ["debug", "release"]
            } else {
                ["release", "debug"]
            } {
                let p = target.join(profile).join(&filename);
                if p.is_file() {
                    return absolute(&p);
                }
            }
        }
        bail!("missing native component {filename}")
    }

    pub fn command(&self, program: &Path) -> Command {
        let mut cmd = Command::new(program);
        cmd.current_dir(&self.root)
            .env("BANDORI_PET_ROOT", &self.root)
            .env("BANDORI_PET_DATA_DIR", &self.data)
            .env("BANDORI_PET_MAIN_PID", std::process::id().to_string())
            .env("BANDORI_PET_IPC_SERVER_NAME", &self.session)
            .env_remove("BANDORI_PLUGIN_COMPONENT_TOKEN")
            .env_remove("BANDORI_PLUGIN_RPC_TOKEN");
        if self.safe {
            cmd.env("BANDORI_PLUGIN_SAFE_MODE", "1");
        }
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
        }
        cmd
    }

    pub fn settings_command(&self) -> Result<Command> {
        let mut cmd = self.settings_program()?;
        cmd.env("BANDORI_HOST", env::current_exe()?)
            .env_remove("BANDORI_PET_DEBUG_LOG");
        Ok(cmd)
    }
    fn settings_program(&self) -> Result<Command> {
        if !self.dev {
            let bin = self
                .root
                .join(format!("settings_process{}", env::consts::EXE_SUFFIX));
            if !bin.is_file() {
                bail!("settings component is missing")
            }
            return Ok(self.command(&bin));
        }
        let python = env::var_os("BANDORI_PYTHON")
            .map(PathBuf::from)
            .or_else(|| {
                ["venv", ".venv"]
                    .iter()
                    .map(|v| {
                        self.root.join(v).join(if cfg!(windows) {
                            "Scripts/python.exe"
                        } else {
                            "bin/python"
                        })
                    })
                    .find(|p| p.is_file())
            })
            .unwrap_or_else(|| {
                if cfg!(windows) {
                    "python.exe"
                } else {
                    "python3"
                }
                .into()
            });
        let mut cmd = self.command(&python);
        cmd.arg("-u")
            .arg(self.root.join("settings_process.py"))
            .env("PYTHONUTF8", "1");
        Ok(cmd)
    }

    pub fn native(&self, program: &str) -> Result<Command> {
        let mut cmd = self.command(&self.executable(program)?);
        cmd.arg("--parent-pid")
            .arg(std::process::id().to_string())
            .arg("--assets-root")
            .arg(&self.root)
            .arg("--root")
            .arg(&self.data);
        for (flag, path) in [
            "--inbound",
            "--reliable-inbound",
            "--broadcast",
            "--control",
        ]
        .into_iter()
        .zip(&self.paths)
        {
            cmd.arg(flag).arg(path);
        }
        Ok(cmd)
    }
}
