//! The built-in signals: their rules, and judging one group of spans by them.

pub mod group;
pub mod insights;
pub mod model;
pub mod rules;

pub use group::{GroupJudge, resolve_config};
pub use insights::{EventFacts, InsightsSummary, Window, insights};
pub use model::{
    DailyCount, RecommendedAction, SignalCatalogItem, SignalDetails, SignalEvent, SignalEvidence,
    SignalInsight, SignalSeverity, SignalSubscription,
};
pub use rules::{catalog, is_builtin};
