"""Compile the actual cgroup rate closure in isolation with rustc."""
import pathlib
import subprocess
import tempfile

root = pathlib.Path(__file__).resolve().parents[1]
source = (root / "src/observability/system.rs").read_text()
prefix = "cpu_used_percent = self.container_cpu.and_then(|(old, at)| {"
start = source.index(prefix) + len(prefix)
end = source.index("\n            });", start)
body = source[start:end]
program = '''use std::time::{Duration,Instant};
fn rate(usage:u64, old:u64, wall_ms:u64, cpus:f64)->Option<f64>{
  let at=Instant::now(); let now=at+Duration::from_millis(wall_ms);
  (|| { BODY })()
}
fn main(){
  assert_eq!(rate(100_000,200_000,1000,1.0),None);
  assert_eq!(rate(100_000,100_000,1000,1.0),Some(0.0));
  assert_eq!(rate(600_000,100_000,1000,1.0),Some(50.0));
  assert_eq!(rate(600_000,100_000,0,1.0),None);
}
'''.replace("BODY", body)
assert "self.container_cpu = None;" in source[end:source.index("let memory",end)]
with tempfile.TemporaryDirectory() as tmp:
    src = pathlib.Path(tmp) / "fixture.rs"
    exe = pathlib.Path(tmp) / "fixture.exe"
    src.write_text(program)
    subprocess.run(["rustc","--edition","2024",str(src),"-o",str(exe)],check=True)
    subprocess.run([str(exe)],check=True)
