include!("../../scripts/connect_rust.rs");

fn main() {
    generate(&[
        "api/v1/signals.proto",
        "api/v1/graph.proto",
        "api/v1/evals.proto",
    ]);
}
