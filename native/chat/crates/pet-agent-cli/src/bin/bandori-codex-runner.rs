use pet_agent_cli::{
    ai_event,
    codex::{self, Overlay},
    Result,
};
use std::{
    env,
    io::{self, BufRead, BufReader, Write},
    process::{Child, Command},
};

/// Reap only our own child on pipe/console errors.
struct Owned(Child);
impl Drop for Owned {
    fn drop(&mut self) {
        if !matches!(self.0.try_wait(), Ok(Some(_))) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }
}

fn run() -> Result<i32> {
    let mut args = env::args_os().skip(1).peekable();
    let mut program = "codex".into();
    let mut workdir = None;
    let mut echo = true;
    let mut ui = Overlay {
        source: "codex".into(),
        character: String::new(),
        language: codex::language(),
    };
    while let Some(arg) = args.peek().and_then(|a| a.to_str()) {
        let argument = arg.to_owned();
        let (opt, inline) = argument
            .split_once('=')
            .map_or((argument.as_str(), None), |(key, value)| (key, Some(value)));
        match opt {
            "--" if inline.is_none() => {
                args.next();
                break;
            }
            "--help" | "-h" if inline.is_none() => {
                println!("bandori-codex-runner [--codex EXE] [--source NAME] [--character ID] [--workdir DIR] [--no-echo] -- PROMPT ...");
                return Ok(0);
            }
            "--no-echo" if inline.is_none() => {
                args.next();
                echo = false;
            }
            "--codex" | "--workdir" | "--source" | "--character" => {
                args.next();
                let value = inline
                    .map(std::ffi::OsString::from)
                    .or_else(|| args.next())
                    .ok_or("Missing option argument")?;
                match opt {
                    "--codex" => program = value,
                    "--workdir" => workdir = Some(value),
                    "--source" => ui.source = value.to_string_lossy().into_owned(),
                    _ => ui.character = value.to_string_lossy().into_owned(),
                }
            }
            _ => break,
        }
    }
    if args.peek().is_none() {
        return Err("Provide a Codex prompt after --".into());
    }
    let (reader, writer) = io::pipe().map_err(|_| "Cannot initialize Codex output")?;
    let mut cmd = Command::new(program);
    cmd.args(["exec", "--json"])
        .args(args)
        .stdout(
            writer
                .try_clone()
                .map_err(|_| "Cannot duplicate output pipe")?,
        )
        .stderr(writer);
    if let Some(dir) = workdir {
        cmd.current_dir(dir);
    }
    // An unavailable overlay must not prevent use of the explicitly requested CLI.
    let mut reported = false;
    let mut publish = |event| {
        if ai_event(&event).is_err() && !reported {
            eprintln!("BandoriPet overlay unavailable");
            reported = true;
        }
    };
    publish(ui.event("thinking", "codex_starting", "codex exec --json"));
    let mut child = match cmd.spawn() {
        Ok(child) => Owned(child),
        Err(e) => {
            publish(ui.event("error", "codex_start_failed", &e.kind().to_string()));
            eprintln!("Failed to start Codex: {}", e.kind());
            return Ok(127);
        }
    };
    drop(cmd);
    let mut reader = BufReader::new(reader);
    let mut output = io::stdout().lock();
    let mut line = Vec::new();
    let mut oversized = false;
    loop {
        let buf = reader.fill_buf().map_err(|_| "Cannot read Codex output")?;
        let end = buf.iter().position(|&c| c == b'\n');
        let n = end.map_or(buf.len(), |i| i + 1);
        if echo && n != 0 {
            output
                .write_all(&buf[..n])
                .and_then(|_| output.flush())
                .map_err(|_| "Cannot echo Codex output")?;
        }
        if line.len() + n > 2 * 1024 * 1024 {
            oversized = true;
        }
        if !oversized {
            line.extend_from_slice(&buf[..n]);
        }
        if end.is_some() || n == 0 {
            let s = String::from_utf8_lossy(&line);
            if !oversized && !s.trim().is_empty() {
                if let Some(event) = ui.line(s.trim()) {
                    publish(event);
                }
            }
            line.clear();
            oversized = false;
        }
        if n == 0 {
            break;
        }
        reader.consume(n);
    }
    let code = child
        .0
        .wait()
        .map_err(|_| "Cannot reap Codex process")?
        .code()
        .unwrap_or(1);
    if code == 0 {
        publish(ui.event("done", "codex_done", ui.tr("task_done")));
    } else {
        publish(ui.event(
            "error",
            "codex_abnormal_exit",
            &ui.tr("exit_code").replace("{code}", &code.to_string()),
        ));
    }
    Ok(code)
}
fn main() {
    let code = run().unwrap_or_else(|e| {
        eprintln!("{e}");
        2
    });
    std::process::exit(code)
}
