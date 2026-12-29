//! The telemetry store and the RPCs that read it.

pub mod codec;
pub mod lake;
pub mod load;
mod maintain;
pub mod otlp;
pub mod read;
pub mod service;

pub use lake::{Catalog, Lake, LakeConfig, Reader};
pub use load::{Batch, Changed, ConnectorGroup, Position};
pub use maintain::FILES_TOGETHER;

/// The messages and the services of `api/`.
pub mod pb {
    include!(concat!(env!("OUT_DIR"), "/pb.rs"));
    pub use api::v1::*;
}
