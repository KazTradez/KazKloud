use cloudroom::session::Journal;
use std::{
    fs,
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::{
        Mutex, MutexGuard,
        atomic::{AtomicU64, Ordering},
    },
    thread,
    time::{Duration, Instant},
    time::{SystemTime, UNIX_EPOCH},
};

// The killed-writer test spawns this test binary. Until exec closes inherited
// descriptors, Linux can briefly keep another test's journal lock alive.
struct Directory(PathBuf, #[allow(dead_code)] MutexGuard<'static, ()>);
impl Directory {
    fn new() -> Self {
        static FIXTURE: Mutex<()> = Mutex::new(());
        let guard = FIXTURE.lock().unwrap_or_else(|e| e.into_inner());
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let name = format!(
            "cloudroom-journal-{}-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        );
        Self(std::env::temp_dir().join(name), guard)
    }
}
impl Drop for Directory {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn pending_records_and_acknowledgements_survive_restart() {
    let dir = Directory::new();
    let mut journal = Journal::open(&dir.0).unwrap();
    assert_eq!(journal.append(b"first native record\n").unwrap(), 1);
    assert_eq!(
        journal.append("early input: héllo\n".as_bytes()).unwrap(),
        2
    );
    journal.acknowledge(1).unwrap();
    assert!(journal.acknowledge(3).is_err());
    assert!(Journal::open(&dir.0).is_err());
    drop(journal);
    fs::write(dir.0.join("pending.tmp"), b"incomplete write").unwrap();
    let mut journal = Journal::open(&dir.0).unwrap();
    assert_eq!((journal.saved(), journal.last()), (1, 2));
    assert_eq!(journal.read(2).unwrap(), "early input: héllo\n".as_bytes());
    assert_eq!(journal.append(b"third").unwrap(), 3);
    journal.acknowledge(3).unwrap();
    journal.acknowledge(3).unwrap();
    assert!(journal.acknowledge(2).is_err());
    drop(journal);
    assert_eq!(Journal::open(&dir.0).unwrap().saved(), 3);
}

#[test]
fn gaps_and_uncertain_writes_fail_closed() {
    let dir = Directory::new();
    let mut journal = Journal::open(&dir.0).unwrap();
    journal.append(b"preserved").unwrap();
    fs::create_dir(dir.0.join("pending.tmp")).unwrap();
    assert!(journal.append(b"failed").is_err());
    fs::remove_dir(dir.0.join("pending.tmp")).unwrap();
    assert!(journal.append(b"must not retry silently").is_err());
    drop(journal);
    let mut journal = Journal::open(&dir.0).unwrap();
    assert_eq!(journal.read(1).unwrap(), b"preserved");
    assert_eq!(journal.append(b"explicit recovery").unwrap(), 2);
    drop(journal);
    fs::remove_file(dir.0.join("00000000000000000001.record")).unwrap();
    assert!(Journal::open(&dir.0).is_err());
}

#[test]
fn journal_survives_killed_writer() {
    const CHILD_DIRECTORY: &str = "CLOUDROOM_JOURNAL_TEST_CHILD";
    if let Some(directory) = std::env::var_os(CHILD_DIRECTORY) {
        let directory = PathBuf::from(directory);
        let mut journal = Journal::open(&directory).unwrap();
        journal.append(b"saved fixture record").unwrap();
        journal.acknowledge(1).unwrap();
        journal.append(b"pending fixture record").unwrap();
        fs::write(directory.join("pending.tmp"), b"partial next record").unwrap();
        fs::write(directory.join("ready"), b"ready").unwrap();
        loop {
            thread::park();
        }
    }

    // Always reap this test's child, including on an assertion failure.
    struct Writer(Child);
    impl Drop for Writer {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }

    let directory = Directory::new();
    let mut writer = Writer(
        Command::new(std::env::current_exe().unwrap())
            .env_clear()
            .env(CHILD_DIRECTORY, &directory.0)
            .args(["--exact", "journal_survives_killed_writer", "--nocapture"])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .unwrap(),
    );
    let deadline = Instant::now() + Duration::from_secs(5);
    while !directory.0.join("ready").exists() {
        assert!(
            writer.0.try_wait().unwrap().is_none(),
            "writer exited early"
        );
        assert!(Instant::now() < deadline, "writer did not become ready");
        thread::sleep(Duration::from_millis(10));
    }
    writer.0.kill().unwrap();
    assert!(!writer.0.wait().unwrap().success());
    let mut recovered = Journal::open(&directory.0).unwrap();
    assert_eq!((recovered.saved(), recovered.last()), (1, 2));
    assert_eq!(recovered.read(2).unwrap(), b"pending fixture record");
    assert_eq!(recovered.append(b"after recovery").unwrap(), 3);
    assert_eq!(recovered.read(1).unwrap(), b"saved fixture record");
}

#[test]
fn invalid_upload_markers_do_not_reopen_as_fresh_batches() {
    let dir = Directory::new();
    let mut journal = Journal::open(&dir.0).unwrap();
    journal.append(b"first").unwrap();
    journal.begin_upload(1).unwrap();
    journal.append(b"later").unwrap();
    drop(journal);
    let marker = dir.0.join("uploading");
    for bytes in [b"broken".as_slice(), b"0", b"3", &[0xff]] {
        fs::write(&marker, bytes).unwrap();
        assert!(Journal::open(&dir.0).is_err());
        assert_eq!(fs::read(&marker).unwrap(), bytes);
    }
    fs::remove_file(&marker).unwrap();
    fs::create_dir(&marker).unwrap();
    assert!(Journal::open(&dir.0).is_err());
    assert!(marker.is_dir());
}

#[test]
fn only_a_missing_or_acknowledged_marker_means_no_pending_upload() {
    let dir = Directory::new();
    let mut journal = Journal::open(&dir.0).unwrap();
    journal.append(b"first").unwrap();
    journal.append(b"second").unwrap();
    drop(journal);
    let mut journal = Journal::open(&dir.0).unwrap();
    assert_eq!(journal.uploading(), None);
    journal.begin_upload(1).unwrap();
    journal.append(b"later").unwrap();
    drop(journal);
    let mut journal = Journal::open(&dir.0).unwrap();
    assert_eq!(journal.uploading(), Some(1));
    journal.acknowledge(1).unwrap();
    drop(journal);
    let journal = Journal::open(&dir.0).unwrap();
    assert_eq!(journal.uploading(), None);
    assert_eq!(journal.last(), 3);
}

#[test]
fn snapshot_cannot_mask_a_gap_before_or_after_its_cursor() {
    for missing in [1_u64, 2, 4] {
        let dir = Directory::new();
        let mut journal = Journal::open(&dir.0).unwrap();
        for id in 1_u64..=5 {
            journal.append(&id.to_le_bytes()).unwrap();
        }
        drop(journal);
        fs::remove_file(dir.0.join(format!("{missing:020}.record"))).unwrap();

        assert!(Journal::open_from(&dir.0, 3).is_err());
        assert_eq!(
            fs::read(dir.0.join("00000000000000000005.record")).unwrap(),
            5_u64.to_le_bytes()
        );
        assert!(!dir.0.join(format!("{missing:020}.record")).exists());
    }
}

#[test]
fn snapshot_cursors_allow_complete_records_but_not_directory_placeholders() {
    let dir = Directory::new();
    let mut journal = Journal::open(&dir.0).unwrap();
    for id in 1_u64..=5 {
        journal.append(&id.to_le_bytes()).unwrap();
    }
    drop(journal);
    for cursor in [0, 2, 5, u64::MAX] {
        let journal = Journal::open_from(&dir.0, cursor).unwrap();
        assert_eq!(journal.last(), 5);
    }
    fs::create_dir(dir.0.join("00000000000000000006.record")).unwrap();
    assert!(Journal::open_from(&dir.0, 5).is_err());
}
