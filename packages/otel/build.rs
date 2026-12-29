use std::{env, path::Path};

/// Generates the messages and the services of `api/` for all crates.
fn main() {
    let api = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../api");
    println!("cargo:rerun-if-changed={}", api.display());
    println!("cargo:rerun-if-changed={}", api.join("../buf.yaml").display());
    // The files are named by their paths from here.
    env::set_current_dir(&api).expect("the repo has api/");
    connectrpc_build::Config::new()
        .use_buf()
        .files(&["v1/trace.proto", "v1/signals.proto", "v1/evals.proto"])
        .include_file("pb.rs")
        .gate_client_feature(true)
        .compile()
        .expect("generate the messages and the services of api/");
}
