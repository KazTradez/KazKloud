//! Pure history upload boundaries. No network, credentials, or local journal access here.
use super::{ApiError, Record};
use reqwest::Url;
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

/// The API may issue short-lived links to a different HTTPS storage origin. The only
/// plaintext exception is the numeric loopback fixture on the API's own origin.
#[derive(Clone)]
pub(super) struct UploadUrlPolicy {
    base: Url,
    local_fixture: bool,
}

fn invalid_link() -> ApiError {
    // Do not include the URL: its signed query is a storage credential.
    ApiError::Network("the API returned an invalid upload link".into())
}

fn absolute_url(raw: &str) -> Result<(Url, &str), ApiError> {
    let Some((scheme, rest)) = raw.split_once("://") else {
        return Err(invalid_link());
    };
    if !matches!(scheme, "https" | "http")
        || !raw.bytes().all(|byte| byte.is_ascii_graphic())
        || raw.contains(['\\', '#'])
    {
        return Err(invalid_link());
    }
    let authority = rest.split(['/', '?']).next().unwrap_or_default();
    if authority.is_empty() || authority.contains('@') {
        return Err(invalid_link());
    }
    let url = Url::parse(raw).map_err(|_| invalid_link())?;
    if url.scheme() != scheme
        || url.host_str().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.port() == Some(0)
    {
        return Err(invalid_link());
    }
    Ok((url, authority))
}

fn numeric_loopback(url: &Url, authority: &str) -> bool {
    let Some(host @ ("127.0.0.1" | "[::1]")) = url.host_str() else {
        return false;
    };
    // Reject aliases and noncanonical numeric spellings before the URL parser
    // normalizes them. The configured fixture always has an explicit port.
    url.port_or_known_default()
        .is_some_and(|port| authority == format!("{host}:{port}"))
}

impl UploadUrlPolicy {
    pub(super) fn new(base: &str) -> Result<Self, ApiError> {
        let (base, authority) = absolute_url(base)?;
        if base.query().is_some() {
            return Err(ApiError::Network("invalid history API URL".into()));
        }
        let local_fixture = base.scheme() == "http" && numeric_loopback(&base, authority);
        if base.scheme() != "https" && !local_fixture {
            return Err(ApiError::Network(
                "history requires HTTPS or the numeric loopback fixture".into(),
            ));
        }
        Ok(Self {
            base,
            local_fixture,
        })
    }

    pub(super) fn local_fixture(&self) -> bool {
        self.local_fixture
    }

    /// Validate the entire batch before the first history body can leave this machine.
    pub(super) fn links(&self, response: &Value, count: usize) -> Result<Vec<Url>, ApiError> {
        let links = response["uploads"].as_array().ok_or_else(invalid_link)?;
        if links.len() != count {
            return Err(ApiError::Network(
                "the API returned the wrong number of upload links".into(),
            ));
        }
        let mut seen = BTreeSet::new();
        links
            .iter()
            .map(|link| {
                let raw = link["url"].as_str().ok_or_else(invalid_link)?;
                let (url, authority) = absolute_url(raw)?;
                // Reject normalization of signed paths/queries rather than send to
                // something different from the URL the API actually issued.
                let approved_transport = url.scheme() == "https"
                    || (self.local_fixture
                        && numeric_loopback(&url, authority)
                        && url.origin() == self.base.origin());
                if url.as_str() != raw
                    || !approved_transport
                    || !seen.insert(url.as_str().to_owned())
                {
                    return Err(invalid_link());
                }
                Ok(url)
            })
            .collect()
    }
}

/// A 412 proves only that some file occupies the upload key. A retry can be
/// acknowledged only after the authenticated record API returns each expected
/// complete record, once, with a strictly advancing cursor.
pub(super) struct Readback {
    session: String,
    remaining: BTreeMap<u64, Value>,
    after: u64,
    last: u64,
}

impl Readback {
    pub(super) fn new(session: &str, list: &[&Record], lines: &[String]) -> Result<Self, ApiError> {
        if list.is_empty() || list.len() != lines.len() {
            return Err(ApiError::Conflict);
        }
        let mut remaining = BTreeMap::new();
        let mut last = 0;
        for (record, line) in list.iter().zip(lines) {
            if record.session_id != session || record.sequence <= last {
                return Err(ApiError::Conflict);
            }
            last = record.sequence;
            let value = serde_json::from_str(line).map_err(|_| ApiError::Conflict)?;
            remaining.insert(last, value);
        }
        Ok(Self {
            session: session.to_owned(),
            remaining,
            after: list[0].sequence - 1,
            last,
        })
    }

    pub(super) fn after(&self) -> u64 {
        self.after
    }

    /// True means receipt complete; false requests the next strictly later page.
    pub(super) fn accept(&mut self, records: &[Record], more: bool) -> Result<bool, ApiError> {
        let previous = self.after;
        for record in records {
            if record.session_id != self.session || record.sequence <= self.after {
                return Err(ApiError::Conflict);
            }
            self.after = record.sequence;
            if let Some(expected) = self.remaining.get(&record.sequence) {
                // The existing API can return a placeholder when a full record
                // is too large. Its size/sequence is not proof of its content.
                if record.data.get("oversized_bytes").is_some()
                    || &serde_json::to_value(record).map_err(|_| ApiError::Conflict)? != expected
                {
                    return Err(ApiError::Conflict);
                }
                self.remaining.remove(&record.sequence);
            }
        }
        if self.remaining.is_empty() {
            Ok(true)
        } else if !more || self.after == previous || self.after >= self.last {
            Err(ApiError::Conflict)
        } else {
            Ok(false)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const REMOTE: &str = "https://api.example.invalid/core";
    const FIXTURE: &str = "http://127.0.0.1:9324/api/core";
    const FIRST: &str = "https://storage.example.invalid/file-a?X-Signature=fixture%2B%2F%3D";
    const SECOND: &str = "https://storage.example.invalid/file-b?X-Signature=fixture-2";

    fn response(urls: &[&str]) -> Value {
        json!({"uploads": urls.iter().map(|url| json!({"url": url})).collect::<Vec<_>>()})
    }

    #[test]
    fn remote_accepts_distinct_https_links_without_changing_signed_queries() {
        let policy = UploadUrlPolicy::new(REMOTE).unwrap();
        assert!(!policy.local_fixture());
        let links = policy.links(&response(&[FIRST, SECOND]), 2).unwrap();
        assert_eq!(links[0].as_str(), FIRST);
        assert_eq!(links[1].as_str(), SECOND);
    }

    #[test]
    fn remote_rejects_plaintext_even_after_a_valid_link() {
        let policy = UploadUrlPolicy::new(REMOTE).unwrap();
        for link in [
            "http://storage.example.invalid/file",
            "http://127.0.0.1:9324/files/a",
        ] {
            assert!(policy.links(&response(&[FIRST, link]), 2).is_err());
        }
    }

    #[test]
    fn loopback_fixture_accepts_only_same_numeric_http_origin() {
        let policy = UploadUrlPolicy::new(FIXTURE).unwrap();
        assert!(policy.local_fixture());
        let first = "http://127.0.0.1:9324/files/a";
        assert_eq!(
            policy.links(&response(&[first]), 1).unwrap()[0].as_str(),
            first
        );
        for link in [
            "http://127.0.0.1:9325/files/a",
            "http://127.1:9324/files/a",
            "http://2130706433:9324/files/a",
            "http://localhost:9324/files/a",
            "http://127.0.0.2:9324/files/a",
            "http://[::1]:9324/files/a",
            "http://storage.example.invalid:9324/files/a",
        ] {
            assert!(policy.links(&response(&[link]), 1).is_err(), "{link}");
        }
        let ipv6 = UploadUrlPolicy::new("http://[::1]:9324/api/core").unwrap();
        assert!(
            ipv6.links(&response(&["http://[::1]:9324/files/a"]), 1)
                .is_ok()
        );
    }

    #[test]
    fn rejects_malformed_or_ambiguous_api_or_signed_link() {
        for base in [
            "http://localhost:9324/api/core",
            "http://127.1:9324/api/core",
            "http://api.example.invalid/core",
            "https:///api.example.invalid/core",
            "https://user@api.example.invalid/core",
            "https://api.example.invalid:0/core",
            "https://api.example.invalid/core?token=fixture",
        ] {
            assert!(UploadUrlPolicy::new(base).is_err(), "{base}");
        }
        let policy = UploadUrlPolicy::new(REMOTE).unwrap();
        for link in [
            "/relative",
            "//storage.example.invalid/file",
            "ftp://storage.example.invalid/file",
            "https:///storage.example.invalid/file",
            "https://@storage.example.invalid/file",
            "https://user:pass@storage.example.invalid/file",
            "https://storage.example.invalid/file#fragment",
            "https://storage.example.invalid:0/file",
            "https://storage.example.invalid/../file",
            "https://storage.example.invalid/file?sig=a b",
            "https://storage.example.invalid/file?sig=a\nb",
            "https://storage.example.invalid\\file",
        ] {
            assert!(policy.links(&response(&[link]), 1).is_err(), "{link}");
        }
    }

    #[test]
    fn malformed_array_member_and_duplicate_links_are_not_silently_filtered() {
        let policy = UploadUrlPolicy::new(REMOTE).unwrap();
        assert!(
            policy
                .links(&json!({"uploads":[{"url":FIRST},{}]}), 1)
                .is_err()
        );
        assert!(
            policy
                .links(&json!({"uploads":[{"url":FIRST},{}]}), 2)
                .is_err()
        );
        assert!(policy.links(&response(&[FIRST, FIRST]), 2).is_err());
        assert!(policy.links(&json!({}), 0).is_err());
    }

    fn record(sequence: u64, data: Value) -> Record {
        Record {
            sequence,
            session_id: "fixture_session".into(),
            kind: "text_delta".into(),
            timestamp_ms: Some(1),
            data,
            native: None,
        }
    }

    fn readback(records: &[Record]) -> Readback {
        let lines = records
            .iter()
            .map(|record| serde_json::to_string(record).unwrap())
            .collect::<Vec<_>>();
        Readback::new(
            "fixture_session",
            &records.iter().collect::<Vec<_>>(),
            &lines,
        )
        .unwrap()
    }

    #[test]
    fn complete_exact_records_across_pages_are_a_receipt() {
        let one = record(2, json!({"text":"one"}));
        let two = record(4, json!({"text":"two"}));
        let mut proof = readback(&[one.clone(), two.clone()]);
        assert_eq!(proof.after(), 1);
        assert!(!proof.accept(&[one], true).unwrap());
        assert_eq!(proof.after(), 2);
        assert!(proof.accept(&[two], false).unwrap());
    }

    #[test]
    fn an_oversized_placeholder_does_not_prove_saved_content() {
        let one = record(2, json!({"text":"one"}));
        let mut proof = readback(&[one]);
        assert!(matches!(
            proof.accept(&[record(2, json!({"oversized_bytes":999}))], false),
            Err(ApiError::Conflict)
        ));
    }

    #[test]
    fn duplicate_receipt_cannot_substitute_for_missing_record() {
        let one = record(2, json!({"text":"one"}));
        let two = record(4, json!({"text":"two"}));
        let mut proof = readback(&[one.clone(), two.clone()]);
        assert!(matches!(
            proof.accept(&[one.clone(), one.clone()], false),
            Err(ApiError::Conflict)
        ));
        let mut proof = readback(&[one.clone(), two]);
        assert!(!proof.accept(std::slice::from_ref(&one), true).unwrap());
        assert!(matches!(
            proof.accept(&[one], true),
            Err(ApiError::Conflict)
        ));
    }

    #[test]
    fn missing_different_cross_session_and_nonadvancing_pages_conflict() {
        let one = record(2, json!({"text":"one"}));
        let two = record(4, json!({"text":"two"}));
        for (page, more) in [
            (vec![], true),
            (vec![one.clone()], false),
            (vec![record(2, json!({"text":"changed"}))], true),
            (
                vec![Record {
                    session_id: "wrong".into(),
                    ..one.clone()
                }],
                true,
            ),
            (vec![two.clone()], true),
        ] {
            let mut proof = readback(&[one.clone(), two.clone()]);
            assert!(matches!(proof.accept(&page, more), Err(ApiError::Conflict)));
        }
    }

    #[test]
    fn invalid_expected_sequence_or_serialization_is_not_a_receipt() {
        let zero = record(0, json!({}));
        let one = record(2, json!({}));
        let serialized = serde_json::to_string(&one).unwrap();
        assert!(
            Readback::new(
                "fixture_session",
                &[&zero],
                std::slice::from_ref(&serialized)
            )
            .is_err()
        );
        assert!(
            Readback::new(
                "fixture_session",
                &[&one, &one],
                &[serialized.clone(), serialized.clone()]
            )
            .is_err()
        );
        assert!(Readback::new("wrong", &[&one], &[serialized]).is_err());
        assert!(Readback::new("fixture_session", &[&one], &["not JSON".into()]).is_err());
        assert!(Readback::new("fixture_session", &[&one], &[]).is_err());
    }
}
