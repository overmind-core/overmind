fn main() {
    println!("cargo:rerun-if-changed=proto/otel/trace/v1/trace.proto");
    connectrpc_build::Config::new()
        .files(&["proto/otel/trace/v1/trace.proto"])
        .use_buf()
        .include_file("_connectrpc.rs")
        // Server-only by default. Generated clients compile with `--features client`.
        .gate_client_feature(true)
        .compile()
        .unwrap();
}
