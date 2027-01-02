//! A literal port of `examples/product/mcp_stdio.py`, the synchronous MCP stdio transport the
//! operator scripts serve. The product owns tool definitions, policy and validation.

use crate::pyj::{self, J, Options, dict, s};
use std::collections::VecDeque;
use std::io::{BufRead, Write};
use std::time::{Duration, Instant};

pub const VERSION: &str = "2025-11-25";
const LIMIT: usize = 65536;

/// How a tool call ends other than with a result.
pub enum Failed {
    /// `ToolError(code)`: a constant, safe failure code for the client.
    Tool(String),
    /// A `ValueError` that leaves `Server.rpc`, which `serve` answers as a parse error.
    Value,
}

pub trait Product {
    /// `product.tools`: the tool definitions by name, in order.
    fn tools(&self) -> &[(String, J)];
    fn invoke(&self, name: &str, args: &J) -> Result<J, Failed>;
}

/// `mcp_stdio.result(value, error)`.
pub fn result(value: J, error: bool) -> Result<J, Failed> {
    let text = pyj::encode(&value).map_err(|_| Failed::Value)?;
    Ok(dict(vec![
        ("structuredContent", value),
        (
            "content",
            J::List(vec![dict(vec![("type", s("text")), ("text", s(&text))])]),
        ),
        ("isError", J::Bool(error)),
    ]))
}

/// `mcp_stdio.tool(name, description, properties, readonly)`.
pub fn tool(name: &str, description: &str, properties: Vec<(&str, J)>, readonly: bool) -> J {
    let required = J::List(properties.iter().map(|(k, _)| s(k)).collect());
    dict(vec![
        ("name", s(name)),
        ("description", s(description)),
        (
            "inputSchema",
            dict(vec![
                ("type", s("object")),
                ("properties", dict(properties)),
                ("required", required),
                ("additionalProperties", J::Bool(false)),
            ]),
        ),
        (
            "annotations",
            dict(vec![
                ("readOnlyHint", J::Bool(readonly)),
                ("destructiveHint", J::Bool(false)),
                ("idempotentHint", J::Bool(true)),
                ("openWorldHint", J::Bool(false)),
            ]),
        ),
    ])
}

fn error(code: i64, message: &str, id: J) -> J {
    dict(vec![
        ("jsonrpc", s("2.0")),
        ("id", id),
        (
            "error",
            dict(vec![("code", pyj::int(code)), ("message", s(message))]),
        ),
    ])
}

#[derive(PartialEq)]
enum Stage {
    New,
    Initializing,
    Ready,
}

pub struct Server<P: Product> {
    info: J,
    product: P,
    stage: Stage,
    calls: VecDeque<Instant>,
}

impl<P: Product> Server<P> {
    pub fn new(product: P, name: &str, version: &str) -> Self {
        Server {
            info: dict(vec![("name", s(name)), ("version", s(version))]),
            product,
            stage: Stage::New,
            calls: VecDeque::new(),
        }
    }

    fn limit(&mut self) -> Result<(), Failed> {
        let stamp = Instant::now();
        while self
            .calls
            .front()
            .is_some_and(|t| *t + Duration::from_secs(60) <= stamp)
        {
            self.calls.pop_front();
        }
        if self.calls.len() >= 90 {
            return Err(Failed::Tool("rate_limited".into()));
        }
        self.calls.push_back(stamp);
        Ok(())
    }

    /// `Server.rpc(message)`: the reply, `None` for none, or `Err` for a ValueError.
    fn rpc(&mut self, message: &J) -> Result<Option<J>, Failed> {
        if !pyj::is_dict(message) || message.get("jsonrpc").is_none_or(|v| *v != s("2.0")) {
            return Ok(Some(error(-32600, "Invalid request", J::Null)));
        }
        let Some(J::Str(method)) = message.get("method") else {
            if ["response", "error", "result"]
                .iter()
                .any(|k| pyj::has(message, k))
            {
                return Ok(None);
            }
            return Ok(Some(error(-32600, "Invalid request", J::Null)));
        };
        let method = method.as_slice();
        let empty = dict(vec![]);
        let params = message.get("params").unwrap_or(&empty);
        if !pyj::has(message, "id") {
            if method == b"notifications/initialized" && self.stage == Stage::Initializing {
                self.stage = Stage::Ready;
            }
            return Ok(None);
        }
        // Checked before the clone, which is then shallow.
        let id = message.get("id").unwrap();
        if !matches!(id, J::Str(_) | J::Int(_)) {
            return Ok(Some(error(-32600, "Invalid id", J::Null)));
        }
        let id = id.clone();
        if !pyj::is_dict(params) {
            return Ok(Some(error(-32602, "Invalid parameters", id)));
        }
        let reply = |result: J| {
            dict(vec![
                ("jsonrpc", s("2.0")),
                ("id", id.clone()),
                ("result", result),
            ])
        };
        if method == b"ping" {
            return Ok(Some(reply(dict(vec![]))));
        }
        if method == b"initialize" && self.stage == Stage::New {
            let version = params.get("protocolVersion");
            let (Some(J::Str(v)), Some(J::Dict(_)), Some(J::Dict(_))) = (
                version,
                params.get("capabilities"),
                params.get("clientInfo"),
            ) else {
                return Ok(Some(error(-32602, "Invalid initialization", id)));
            };
            self.stage = Stage::Initializing;
            let chosen = if v == b"2025-06-18" || v == VERSION.as_bytes() {
                J::Str(v.clone())
            } else {
                s(VERSION)
            };
            return Ok(Some(reply(dict(vec![
                ("protocolVersion", chosen),
                (
                    "capabilities",
                    dict(vec![("tools", dict(vec![("listChanged", J::Bool(false))]))]),
                ),
                ("serverInfo", self.info.clone()),
            ]))));
        }
        if self.stage != Stage::Ready {
            return Ok(Some(error(-32002, "Initialize the server first", id)));
        }
        if method == b"tools/list" {
            if params.get("cursor").is_some_and(|c| *c != J::Null) {
                return Ok(Some(error(-32602, "Unknown cursor", id)));
            }
            let tools = self
                .product
                .tools()
                .iter()
                .map(|(_, t)| t.clone())
                .collect();
            return Ok(Some(reply(dict(vec![("tools", J::List(tools))]))));
        }
        if method == b"tools/call" {
            let name = match params.get("name") {
                Some(J::Str(n)) => std::str::from_utf8(n)
                    .ok()
                    .filter(|n| self.product.tools().iter().any(|(t, _)| t == n)),
                _ => None,
            };
            let Some(name) = name.map(str::to_string) else {
                return Ok(Some(error(-32602, "Unknown or unauthorized tool", id)));
            };
            let arguments = params.get("arguments").unwrap_or(&empty);
            if !pyj::is_dict(arguments)
                || pyj::keys(params)
                    .iter()
                    .any(|k| ![&b"name"[..], b"arguments", b"_meta"].contains(k))
            {
                return Ok(Some(error(-32602, "Invalid call", id)));
            }
            let outcome = self
                .limit()
                .and_then(|()| self.product.invoke(&name, arguments));
            return match outcome {
                Ok(r) => Ok(Some(reply(r))),
                Err(Failed::Tool(code)) => {
                    Ok(Some(reply(result(dict(vec![("error", s(&code))]), true)?)))
                }
                Err(Failed::Value) => Err(Failed::Value),
            };
        }
        Ok(Some(error(-32601, "Method not found", id)))
    }
}

/// `mcp_stdio.serve(server)`: one JSON-RPC message per line on standard input, one reply per
/// line on standard output.
pub fn serve<P: Product>(server: &mut Server<P>) -> std::io::Result<()> {
    let stdin = std::io::stdin();
    let mut input = stdin.lock();
    let stdout = std::io::stdout();
    loop {
        let mut line = read_line(&mut input, LIMIT + 1)?;
        if line.is_empty() {
            return Ok(());
        }
        let mut reply = None;
        let mut parsed = false;
        if line.len() > LIMIT {
            while !line.is_empty() && !line.ends_with(b"\n") {
                line = read_line(&mut input, LIMIT + 1)?;
            }
        } else if let Ok(text) = std::str::from_utf8(&line)
            && let Ok(message) = mw_engine::pylib::json::loads(
                text,
                Options {
                    unique_keys: true,
                    signed_zero: true,
                    ..Options::default()
                },
            )
        {
            match server.rpc(&message) {
                Ok(r) => {
                    reply = r;
                    parsed = true;
                }
                Err(Failed::Value | Failed::Tool(_)) => {}
            }
        }
        if !parsed {
            reply = Some(error(-32700, "Parse error", J::Null));
        }
        if let Some(r) = reply {
            // A reply Python could not encode raises out of serve; none of ours holds a float.
            let text = pyj::encode(&r).map_err(|_| std::io::Error::other("ValueError"))?;
            let mut out = stdout.lock();
            out.write_all(text.as_bytes())?;
            out.write_all(b"\n")?;
            out.flush()?;
        }
    }
}

/// `stream.readline(limit)` on a buffered binary stream.
fn read_line(input: &mut impl BufRead, limit: usize) -> std::io::Result<Vec<u8>> {
    let mut line = Vec::new();
    while line.len() < limit {
        let buf = input.fill_buf()?;
        if buf.is_empty() {
            break;
        }
        let room = limit - line.len();
        let take = buf.iter().take(room).position(|b| *b == b'\n');
        let n = take.map_or(buf.len().min(room), |i| i + 1);
        line.extend_from_slice(&buf[..n]);
        input.consume(n);
        if take.is_some() {
            break;
        }
    }
    Ok(line)
}
