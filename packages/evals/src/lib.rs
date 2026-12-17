//! The scoring engine: live spans, trajectories and dataset rows.

pub mod checks;
pub mod evidence;
pub mod jev;
pub mod model;
pub mod output;
pub mod processor;
pub mod runner;
pub mod script;
pub mod store;
pub mod trajectory;

pub use checks::{BuiltinCheck, default_catalog_rows, evaluate_deterministic};
pub use jev::{
    ChoiceAnswer, ChoiceQuestion, DecisionBackend, DecisionError, JevClientConfig,
    OpenRouterJevClient, ProviderSpend, SpendQueue,
};
pub use model::{
    EvalMatrixRow, EvalRowType, JudgeOption, Metric, SpanEvalState, SpanMetric,
    TrajectoryEvalState,
};
pub use output::{Output, score_output};
pub use runner::{
    DEFAULT_MAX_SPANS_PER_TICK, DEFAULT_SCAN_SPAN_LIMIT, DEFAULT_WINDOW_DAYS, EvalMatrixProvider,
    EvalRunner, EvalTickReport, ProjectEvalConfig, StaticMatrixProvider, TraceEvalReport,
    TraceReader,
};
pub use store::{EvalScoreRecord, EvalStore, PastEval};
