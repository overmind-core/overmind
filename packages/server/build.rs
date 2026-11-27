fn main() {
    println!("cargo:rerun-if-changed=proto/otel/signals/v1/signals.proto");
    println!("cargo:rerun-if-changed=proto/otel/graph/v1/graph.proto");
    connectrpc_build::Config::new()
        .files(&[
            "proto/otel/signals/v1/signals.proto",
            "proto/otel/graph/v1/graph.proto",
        ])
        .use_buf()
        .include_file("_connectrpc.rs")
        .gate_client_feature(true)
        .compile()
        .unwrap();
}
