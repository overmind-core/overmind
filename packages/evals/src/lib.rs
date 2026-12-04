//! Live span and trajectory evaluation engine in Rust, mirroring `overbae/innermind/`.

pub mod checks;
pub mod evidence;
pub mod jev;
pub mod model;
pub mod processor;
pub mod runner;
pub mod store;
pub mod trajectory;

pub use checks::{BuiltinCheck, default_catalog_rows, evaluate_deterministic, parse_header_constants};
pub use jev::{
    ChoiceAnswer, ChoiceQuestion, DecisionBackend, DecisionError, JevClientConfig,
    OpenRouterJevClient, ProviderSpend, SpendQueue,
};
pub use model::{
    EvalMatrixRow, EvalRowType, JudgeOption, Metric, SpanEvalState, SpanMetric,
    TrajectoryEvalState,
};
pub use runner::{
    DEFAULT_MAX_SPANS_PER_TICK, DEFAULT_SCAN_SPAN_LIMIT, DEFAULT_WINDOW_DAYS, EvalMatrixProvider,
    EvalRunner, EvalTickReport, ProjectEvalConfig, StaticMatrixProvider, TraceEvalReport,
    TraceReader,
};
pub use store::{EvalScoreRecord, EvalStore};
