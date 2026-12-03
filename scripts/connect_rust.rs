use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

fn generate(paths: &[&str]) {
    let manifest = PathBuf::from(env::var("CARGO_MANIFEST_DIR").unwrap());
    let repo = manifest.join("../..");
    let out_dir = PathBuf::from(env::var("OUT_DIR").unwrap());
    let buffa_out = out_dir.join("buffa");
    let connect_out = out_dir.join("connect");
    if paths.is_empty() {
        watch(&repo.join("api"));
    } else {
        for path in paths {
            println!("cargo:rerun-if-changed={}", repo.join(path).display());
        }
    }
    println!("cargo:rerun-if-changed={}", repo.join("buf.yaml").display());
    println!("cargo:rerun-if-changed={}", repo.join("buf.lock").display());

    // Remote plugins write into OUT_DIR, so the stubs are not committed.
    let template = format!(
        r#"version: v2
clean: true
inputs:
  - directory: api
plugins:
  - remote: buf.build/anthropics/buffa:v0.9.1
    out: {buffa}
    opt:
      - views=true
      - json=true
  - remote: buf.build/connectrpc/rust:v0.9.0
    out: {connect}
    opt:
      - buffa_module=crate::pb::messages
      - gate_client_feature=client
"#,
        buffa = yaml_string(&buffa_out),
        connect = yaml_string(&connect_out),
    );
    let template_path = out_dir.join("buf.gen.yaml");
    fs::write(&template_path, template).unwrap();

    let mut cmd = Command::new("buf");
    cmd.current_dir(&repo)
        .arg("generate")
        .arg("--template")
        .arg(&template_path);
    for path in paths {
        cmd.arg("--path").arg(path);
    }
    let status = cmd
        .status()
        .expect("buf is required to generate Connect stubs");
    if !status.success() {
        panic!("buf generate failed");
    }
}

fn watch(dir: &Path) {
    println!("cargo:rerun-if-changed={}", dir.display());
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.is_dir() {
            watch(&path);
        } else {
            println!("cargo:rerun-if-changed={}", path.display());
        }
    }
}

fn yaml_string(path: &Path) -> String {
    format!("\"{}\"", path.display())
}
