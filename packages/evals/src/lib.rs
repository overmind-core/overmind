//! The scoring engine: live traces, and the outputs of evaluation runs. It stores nothing.

pub mod checks;
pub mod evidence;
pub mod jev;
pub mod model;
pub mod output;
pub mod script;
pub mod span;
pub mod trace;
pub mod trajectory;

pub use checks::{BuiltinCheck, default_catalog_rows, evaluate_deterministic};
pub use jev::{
    ChoiceAnswer, ChoiceQuestion, DecisionBackend, DecisionError, JevClientConfig,
    OpenRouterJevClient, ProviderSpend, SpendQueue,
};
pub use model::{
    EvalMatrixRow, EvalRowType, JudgeOption, Metric, SpanEvalState, SpanMetric, TrajectoryEvalState,
};
pub use output::{Output, score_output};
pub use trace::{Judged, Next, ProjectChecks, Unanswered, judge_trace};
