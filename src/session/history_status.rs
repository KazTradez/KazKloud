//! Pure status metadata: local-only history is not an external upload backlog.

#[derive(Debug, PartialEq, Eq)]
pub(crate) struct ExternalHistoryStatus {
    pub(crate) mode: &'static str,
    pub(crate) pending_records: Option<u64>,
    pub(crate) last_remote_upload_succeeded: Option<bool>,
}

pub(crate) fn external_history_status(
    saves_externally: bool,
    pending_records: u64,
    last_upload_result: Option<bool>,
) -> ExternalHistoryStatus {
    if saves_externally {
        ExternalHistoryStatus {
            mode: "external",
            pending_records: Some(pending_records),
            last_remote_upload_succeeded: last_upload_result,
        }
    } else {
        ExternalHistoryStatus {
            mode: "local_only",
            pending_records: None,
            last_remote_upload_succeeded: None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn local_only_is_not_a_backlog_or_a_failed_upload() {
        for result in [None, Some(false), Some(true)] {
            assert_eq!(
                external_history_status(false, 37, result),
                ExternalHistoryStatus {
                    mode: "local_only",
                    pending_records: None,
                    last_remote_upload_succeeded: None,
                }
            );
        }
    }

    #[test]
    fn external_not_attempted_has_unknown_outcome() {
        assert_eq!(
            external_history_status(true, 37, None),
            ExternalHistoryStatus {
                mode: "external",
                pending_records: Some(37),
                last_remote_upload_succeeded: None,
            }
        );
    }

    #[test]
    fn external_failure_is_distinct_from_no_attempt() {
        assert_eq!(
            external_history_status(true, 37, Some(false)),
            ExternalHistoryStatus {
                mode: "external",
                pending_records: Some(37),
                last_remote_upload_succeeded: Some(false),
            }
        );
    }

    #[test]
    fn successful_remote_call_does_not_imply_acknowledgement() {
        let unacknowledged = external_history_status(true, 37, Some(true));
        assert_eq!(unacknowledged.pending_records, Some(37));
        assert_eq!(unacknowledged.last_remote_upload_succeeded, Some(true));
        let acknowledged = external_history_status(true, 0, Some(true));
        assert_eq!(acknowledged.pending_records, Some(0));
        assert_eq!(acknowledged.last_remote_upload_succeeded, Some(true));
    }
}
