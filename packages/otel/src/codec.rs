use std::io::Read;

use axum::http::{HeaderMap, header};
use bytes::Bytes;
use flate2::read::GzDecoder;
use serde::{
    Serialize,
    de::{DeserializeOwned, DeserializeSeed, MapAccess, SeqAccess, Visitor},
};

const MAX_DECOMPRESSED_BYTES: usize = 64 * 1024 * 1024;
const MAX_JSON_VALUES: usize = 1_000_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Format {
    Proto,
    Json,
}

impl Format {
    /// `proto_types` lists the protobuf media types the endpoint accepts.
    pub fn from_headers(headers: &HeaderMap, proto_types: &[&str]) -> Option<Self> {
        let content_type = headers
            .get(header::CONTENT_TYPE)?
            .to_str()
            .ok()?
            .split(';')
            .next()?
            .trim()
            .to_ascii_lowercase();
        if content_type == "application/json" {
            Some(Self::Json)
        } else if proto_types.contains(&content_type.as_str()) {
            Some(Self::Proto)
        } else {
            None
        }
    }

    pub fn decode<M: prost::Message + Default + DeserializeOwned>(
        self,
        body: &[u8],
    ) -> Result<M, String> {
        if body.len() > MAX_DECOMPRESSED_BYTES {
            return Err("body exceeds decompressed size limit".into());
        }
        match self {
            Self::Proto => M::decode(body).map_err(|e| e.to_string()),
            Self::Json => decode_json(body),
        }
    }

    pub fn encode<M: prost::Message + Serialize>(self, message: &M) -> Vec<u8> {
        match self {
            Self::Proto => message.encode_to_vec(),
            Self::Json => serde_json::to_vec(message).expect("protobuf messages serialize to JSON"),
        }
    }
}

// Enforce a shared allocation budget while parsing, before constructing typed
// requests: tiny containers can expand far beyond their wire size.
pub fn decode_json<M: DeserializeOwned>(body: &[u8]) -> Result<M, String> {
    if body.len() > MAX_DECOMPRESSED_BYTES {
        return Err("body exceeds decompressed size limit".into());
    }
    let mut parser = serde_json::Deserializer::from_slice(body);
    let value = (&mut JsonBudget(MAX_JSON_VALUES))
        .deserialize(&mut parser)
        .map_err(|e| e.to_string())?;
    parser.end().map_err(|e| e.to_string())?;
    M::deserialize(value).map_err(|e| e.to_string())
}

struct JsonBudget(usize);

impl<'de> DeserializeSeed<'de> for &mut JsonBudget {
    type Value = serde_json::Value;

    fn deserialize<D: serde::Deserializer<'de>>(self, parser: D) -> Result<Self::Value, D::Error> {
        self.0 = self.0.checked_sub(1).ok_or_else(|| {
            serde::de::Error::custom("too many JSON values; split the export into smaller batches")
        })?;
        parser.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for &mut JsonBudget {
    type Value = serde_json::Value;

    fn expecting(&self, formatter: &mut std::fmt::Formatter) -> std::fmt::Result {
        formatter.write_str("a JSON value")
    }

    fn visit_bool<E: serde::de::Error>(self, value: bool) -> Result<Self::Value, E> {
        Ok(value.into())
    }
    fn visit_i64<E: serde::de::Error>(self, value: i64) -> Result<Self::Value, E> {
        Ok(value.into())
    }
    fn visit_u64<E: serde::de::Error>(self, value: u64) -> Result<Self::Value, E> {
        Ok(value.into())
    }
    fn visit_f64<E: serde::de::Error>(self, value: f64) -> Result<Self::Value, E> {
        serde_json::Number::from_f64(value)
            .map(serde_json::Value::Number)
            .ok_or_else(|| E::custom("invalid JSON number"))
    }
    fn visit_str<E: serde::de::Error>(self, value: &str) -> Result<Self::Value, E> {
        Ok(value.into())
    }
    fn visit_unit<E: serde::de::Error>(self) -> Result<Self::Value, E> {
        Ok(serde_json::Value::Null)
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut values: A) -> Result<Self::Value, A::Error> {
        let mut array = Vec::new();
        while let Some(value) = values.next_element_seed(&mut *self)? {
            array.push(value);
        }
        Ok(serde_json::Value::Array(array))
    }

    fn visit_map<A: MapAccess<'de>>(self, mut values: A) -> Result<Self::Value, A::Error> {
        let mut object = serde_json::Map::new();
        while let Some(key) = values.next_key::<String>()? {
            if object.contains_key(&key) {
                return Err(serde::de::Error::custom("duplicate JSON field"));
            }
            object.insert(key, values.next_value_seed(&mut *self)?);
        }
        Ok(serde_json::Value::Object(object))
    }
}

/// The body with any `content_encoding_header` gzip removed.
pub fn decompress(
    headers: &HeaderMap,
    content_encoding_header: &str,
    body: Bytes,
) -> Result<Bytes, String> {
    if body.len() > MAX_DECOMPRESSED_BYTES {
        return Err("body exceeds decompressed size limit".into());
    }
    let encoding = headers
        .get(content_encoding_header)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("identity")
        .trim()
        .to_ascii_lowercase();
    match encoding.as_str() {
        "" | "identity" => Ok(body),
        "gzip" => {
            let mut out = Vec::new();
            GzDecoder::new(body.as_ref())
                .take(MAX_DECOMPRESSED_BYTES as u64 + 1)
                .read_to_end(&mut out)
                .map_err(|e| format!("invalid gzip body: {e}"))?;
            if out.len() > MAX_DECOMPRESSED_BYTES {
                return Err("body exceeds decompressed size limit".into());
            }
            Ok(out.into())
        }
        other => Err(format!("unsupported encoding {other}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::{Compression, write::GzEncoder};
    use std::io::Write;

    #[test]
    fn limits_total_values_across_nested_arrays_before_typed_decoding() {
        let branch = "{},".repeat(MAX_JSON_VALUES / 2) + "{}";
        let body = format!(r#"{{"ignored":[[{branch}],[{branch}]]}}"#);
        let error = Format::Json
            .decode::<opentelemetry_proto::tonic::collector::trace::v1::ExportTraceServiceRequest>(
                body.as_bytes(),
            )
            .unwrap_err();
        assert!(error.contains("too many JSON values"), "{error}");
    }

    #[test]
    fn keeps_normal_json_values_and_forward_compatible_fields() {
        let body =
            br#"{"resourceSpans":[],"extension":{"values":[true,null,-1,1.5,"text\\value"]}}"#;
        let decoded = Format::Json
            .decode::<opentelemetry_proto::tonic::collector::trace::v1::ExportTraceServiceRequest>(
                body,
            )
            .unwrap();
        assert!(decoded.resource_spans.is_empty());
        assert!(decode_json::<serde_json::Value>(body).is_ok());
    }

    #[test]
    fn rejects_duplicate_fields_and_trailing_data() {
        for body in [
            br#"{"resourceSpans":[],"resourceSpans":[]}"#.as_slice(),
            br#"{"resourceSpans":[]} {}"#.as_slice(),
        ] {
            assert!(Format::Json.decode::<opentelemetry_proto::tonic::collector::trace::v1::ExportTraceServiceRequest>(body).is_err());
        }
    }

    #[test]
    fn retains_the_json_recursion_limit() {
        let body = "[".repeat(200) + &"]".repeat(200);
        assert!(decode_json::<serde_json::Value>(body.as_bytes()).is_err());
    }

    #[test]
    fn rejects_gzip_that_exceeds_the_decompressed_limit() {
        let mut encoder = GzEncoder::new(Vec::new(), Compression::fast());
        encoder
            .write_all(&vec![b' '; MAX_DECOMPRESSED_BYTES + 1])
            .unwrap();
        let mut headers = HeaderMap::new();
        headers.insert("content-encoding", "gzip".parse().unwrap());
        assert!(
            decompress(
                &headers,
                "content-encoding",
                encoder.finish().unwrap().into()
            )
            .is_err()
        );
    }

    #[test]
    fn rejects_oversized_json_before_decoding() {
        let mut body = vec![b' '; MAX_DECOMPRESSED_BYTES + 1];
        body[0] = b'{';
        body[1] = b'}';
        assert!(Format::Json.decode::<opentelemetry_proto::tonic::collector::trace::v1::ExportTraceServiceRequest>(&body).is_err());
    }
}
