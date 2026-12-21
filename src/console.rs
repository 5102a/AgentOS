//! Optional, on-demand interactive view of the CLI. The listener is loopback only.
//! GET only serves a constant empty shell. No authority or machine data in the HTML.
use crate::dashboard;
use agentos_sdk::{AgentOs, Error, ProjectQuery, Result, check};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    io::{BufRead, BufReader, Read, Write},
    net::{Ipv4Addr, TcpListener, TcpStream},
    path::Path,
    process::Command,
    sync::{
        Arc, Mutex,
        atomic::{AtomicUsize, Ordering},
    },
    thread,
    time::{Duration, Instant},
};
use uuid::Uuid;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Enrollment {
    id: String,
    enabled: bool,
}
fn action(os: &AgentOs, route: &str, args: &[u8]) -> Result<Value> {
    match route {
        "/snapshot" if args == b"{}" => os.snapshot(500),
        "/projects" => os.projects(&serde_json::from_slice::<ProjectQuery>(args)?),
        "/enroll" => {
            let input: Enrollment = serde_json::from_slice(args)?;
            os.set_registered(&input.id, input.enabled)
        }
        "/rescan" if args == b"{}" => os.scan_projects(&[]),
        "/verify" if args == b"{}" => os.verify(),
        _ => Err(Error("unsupported_request")),
    }
}
struct Response {
    code: &'static str,
    ty: &'static str,
    body: String,
}
impl Response {
    fn send(&self, stream: &mut TcpStream) -> Result<()> {
        write!(
            stream,
            "HTTP/1.1 {}\r\nContent-Type: {}; charset=utf-8\r\nContent-Length: {}\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nX-Content-Type-Options: nosniff\r\nX-Frame-Options: DENY\r\nCross-Origin-Resource-Policy: same-origin\r\nContent-Security-Policy: frame-ancestors 'none'; object-src 'none'\r\nConnection: close\r\n\r\n{}",
            self.code,
            self.ty,
            self.body.len(),
            self.body
        )?;
        Ok(())
    }
}
struct Server {
    host: String,
    authorization: String,
    shell: String,
    last: Mutex<Instant>,
    count: AtomicUsize,
}
impl Server {
    fn request(&self, stream: &mut TcpStream, home: &Path) -> Result<Response> {
        let mut input = BufReader::new(stream).take(16384);
        let mut request = String::new();
        input.read_line(&mut request)?;
        let mut headers = BTreeMap::new();
        loop {
            let mut line = String::new();
            check(input.read_line(&mut line)? > 0, "incomplete_header")?;
            if line == "\r\n" {
                break;
            }
            let (key, value) = line.split_once(':').ok_or(Error("invalid_header"))?;
            check(
                !key.is_empty() && key.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-'),
                "invalid_header",
            )?;
            check(
                headers
                    .insert(key.to_ascii_lowercase(), value.trim().to_string())
                    .is_none(),
                "duplicate_header",
            )?;
        }
        let header = |k: &str| headers.get(k).map(String::as_str).unwrap_or("");
        check(
            header("host") == self.host && !headers.contains_key("transfer-encoding"),
            "bad_host",
        )?;
        if request == "GET / HTTP/1.1\r\n" {
            return Ok(Response {
                code: "200 OK",
                ty: "text/html",
                body: self.shell.clone(),
            });
        }
        if request == "GET /favicon.ico HTTP/1.1\r\n" {
            return Ok(Response {
                code: "204 No Content",
                ty: "image/x-icon",
                body: String::new(),
            });
        }
        let endpoint = request
            .strip_prefix("POST ")
            .and_then(|s| s.strip_suffix(" HTTP/1.1\r\n"))
            .ok_or(Error("unsupported_method"))?;
        check(
            header("origin") == format!("http://{}", self.host)
                && header("authorization") == self.authorization
                && header("content-type") == "application/json"
                && matches!(header("sec-fetch-site"), "" | "same-origin"),
            "forbidden",
        )?;
        let length = header("content-length")
            .parse::<usize>()
            .map_err(|_| Error("invalid_length"))?;
        check(length <= 4096, "body_too_large")?;
        let mut raw = vec![0; length];
        input.into_inner().read_exact(&mut raw)?;
        *self.last.lock().map_err(|_| Error("console_closed"))? = Instant::now();
        let os = AgentOs::open(home)?;
        let result = action(&os, endpoint, &raw);
        let (code, body) = match result {
            Ok(value) => ("200 OK", value),
            Err(e) => ("400 Bad Request", json!({"error":e.0})),
        };
        Ok(Response {
            code,
            ty: "application/json",
            body: body.to_string(),
        })
    }
}
fn open(url: &str) -> Result<()> {
    let path = if cfg!(target_os = "macos") {
        "/usr/bin/open"
    } else {
        "/usr/bin/xdg-open"
    };
    let status = Command::new(path).arg(url).status()?;
    check(status.success(), "browser_unavailable")
}
pub fn serve(os: &AgentOs, port: u16, browse: bool, idle: u64, page: &str) -> Result<()> {
    check((15..=86400).contains(&idle), "invalid_idle_timeout")?;
    let socket = TcpListener::bind((Ipv4Addr::LOCALHOST, port))?;
    socket.set_nonblocking(true)?;
    let host = socket.local_addr()?.to_string();
    let token = format!("{}{}", Uuid::new_v4().simple(), Uuid::new_v4().simple());
    let url = format!("http://{host}/#{token}");
    let inner = Arc::new(Server {
        host,
        authorization: format!("Bearer {token}"),
        shell: dashboard::render(&json!({"live":true,"page":page}))?,
        last: Mutex::new(Instant::now()),
        count: AtomicUsize::new(0),
    });
    if browse {
        open(&url)?;
        eprintln!("AgentOS · Local console open. Stop with Ctrl+C. Idle timeout {idle}s.");
    } else {
        // The local operator needs this one-time session URL. Never write it to the event ledger.
        println!("{url}");
        std::io::stdout().flush()?;
    }
    while inner
        .last
        .lock()
        .map_err(|_| Error("console_closed"))?
        .elapsed()
        < Duration::from_secs(idle)
    {
        match socket.accept() {
            Ok((mut stream, peer)) => {
                if !peer.ip().is_loopback() || inner.count.load(Ordering::Relaxed) >= 6 {
                    continue;
                }
                let service = inner.clone();
                let home = os.home().to_owned();
                service.count.fetch_add(1, Ordering::Relaxed);
                thread::spawn(move || {
                    if stream
                        .set_read_timeout(Some(Duration::from_secs(4)))
                        .is_ok()
                        && stream
                            .set_write_timeout(Some(Duration::from_secs(8)))
                            .is_ok()
                    {
                        let reply =
                            service
                                .request(&mut stream, &home)
                                .unwrap_or_else(|_| Response {
                                    code: "403 Forbidden",
                                    ty: "text/plain",
                                    body: "Request refused".into(),
                                });
                        let _ = reply.send(&mut stream);
                    }
                    service.count.fetch_sub(1, Ordering::Relaxed);
                });
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(50))
            }
            Err(e) => return Err(e.into()),
        }
    }
    Ok(())
}
