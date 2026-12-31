use pet_mcp::{CancellationToken, Client, Config, Error};
use serde_json::json;
use std::{sync::Arc, time::Duration};
use tokio::time::sleep;

const SERVER: &str = r#"
import sys, json, os
batch = []
cancelled = []
def send(i, result):
    print(json.dumps(dict(jsonrpc='2.0', id=i, result=result)), flush=True)
for line in sys.stdin:
    r = json.loads(line)
    i = r.get('id')
    m = r['method']
    p = r['params']
    if m == 'initialize':
        print('x'*200000, file=sys.stderr, flush=True)
        send(i, dict(protocolVersion=os.environ['VERSION']))
    elif m == 'notifications/initialized':
        assert i is None
    elif m == 'notifications/cancelled':
        cancelled.append(p['requestId'])
        send(p['requestId'], 'late')
    elif m == 'tools/list':
        if 'cursor' in p:
            assert p['cursor'] == 'next'
            send(i, dict(tools=[dict(name='b')]))
        else:
            send(i, dict(tools=[dict(name='a')],nextCursor='next'))
    elif p['name'] == 'batch':
        batch.append((i,p['index']))
        if len(batch)==100:
            for pair in reversed(batch):
                send(*pair)
                send(*pair)
    elif p['name'] == 'exit':
        sys.exit(7)
    elif p['name'] == 'descendant':
        import subprocess
        descendant = subprocess.Popen([sys.executable, '-c',
            "import socket,sys,time; sock=socket.create_connection((sys.argv[1],int(sys.argv[2]))); print('started',flush=True); time.sleep(10)",
            "127.0.0.1", str(p['port'])], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        line = descendant.stdout.readline()
        if line.strip() != b'started':
            send(i, repr(line + descendant.stdout.read()))
            continue
        send(i, 'started')
    elif p['name'] == 'check':
        print('broken\n\n{}')
        send(999999, 'mismatch')
        send(i, cancelled)
    elif p['name'] == 'hang':
        continue
    else:
        raise AssertionError(p)
"#;

#[tokio::test]
async fn closing_stdio_reaps_server_descendants_too() {
    use tokio::{io::AsyncReadExt, net::TcpListener, time::timeout};
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let client = Client::new(config());
    let reply = client
        .request(
            "tools/call",
            json!({"name":"descendant","port":port}),
            &CancellationToken::new(),
        )
        .await
        .unwrap();
    assert_eq!(reply, "started");
    let (mut descendant, _) = timeout(Duration::from_secs(4), listener.accept())
        .await
        .unwrap()
        .unwrap();
    client.close().await;
    let closed = timeout(Duration::from_secs(3), descendant.read(&mut [0u8]))
        .await
        .unwrap();
    match closed {
        Ok(n) => assert_eq!(n, 0),
        Err(e) => assert_eq!(e.kind(), std::io::ErrorKind::ConnectionReset),
    }
}

fn config() -> Config {
    Config {
        command: std::env::var("PYO3_PYTHON")
            .unwrap_or_else(|_| if cfg!(windows) { "python" } else { "python3" }.into()),
        args: vec!["-c".into(), SERVER.into()],
        env: [("VERSION".into(), "2025-06-18".into())].into(),
        max_concurrency: Some(100),
        timeout_seconds: Some(5),
        ..Config::default()
    }
}

#[tokio::test]
async fn concurrent_initialization_and_out_of_order_duplicate_replies() {
    let c = Arc::new(Client::new(config()));
    let mut tasks = tokio::task::JoinSet::new();
    for i in 0..100 {
        let c = c.clone();
        tasks.spawn(async move {
            let result = c
                .request(
                    "tools/call",
                    json!({"name":"batch","index":i}),
                    &CancellationToken::new(),
                )
                .await
                .unwrap();
            assert_eq!(result, i);
        });
    }
    while let Some(r) = tasks.join_next().await {
        r.unwrap();
    }
    c.close().await;
    c.close().await;
    assert!(!c.alive());
}

#[tokio::test]
async fn cancellation_timeout_late_response_and_process_failure() {
    let c = Client::new(Config {
        timeout_seconds: Some(1),
        ..config()
    });
    let cancel = CancellationToken::new();
    cancel.cancel();
    assert!(matches!(
        c.request("tools/list", json!({}), &cancel).await,
        Err(Error::Cancelled)
    ));
    let never = CancellationToken::new();
    let list = c.request("tools/list", json!({}), &never).await.unwrap();
    assert_eq!(list["tools"], json!([{"name":"a"},{"name":"b"}]));
    let token = CancellationToken::new();
    let call = |name: &str| c.request("tools/call", json!({"name":name}), &never);
    let (r, _) = tokio::join!(
        c.request("tools/call", json!({"name":"hang"}), &token),
        async {
            sleep(Duration::from_millis(50)).await;
            token.cancel();
            token.cancel();
        }
    );
    assert!(matches!(r, Err(Error::Cancelled)));
    assert!(matches!(call("hang").await, Err(Error::Timeout(_))));
    assert_eq!(call("check").await.unwrap(), json!([5, 6]));
    let (a, b) = tokio::join!(call("hang"), call("exit"));
    assert!(matches!(a, Err(Error::Protocol(_) | Error::Closed)));
    assert!(matches!(b, Err(Error::Protocol(_) | Error::Closed)));
    assert!(!c.alive());
    c.close().await;
}

#[tokio::test]
async fn simultaneous_completion_timeout_and_cancellation_are_single_shot() {
    let c = Client::new(Config {
        timeout_seconds: Some(1),
        ..config()
    });
    let never = CancellationToken::new();
    c.request("initialize", json!({}), &never).await.unwrap();
    let check = || c.request("tools/call", json!({"name":"check"}), &never);
    for name in ["hang", "check"] {
        let cancel = CancellationToken::new();
        let mut pending = Box::pin(c.request("tools/call", json!({"name":name}), &cancel));
        // Queue this call without yielding to the writer, then leave its
        // caller parked. The subsequent check is a barrier on the same pipe.
        tokio::select! {
            biased;
            result = &mut pending => panic!("unexpected synchronous reply {result:?}"),
            _ = std::future::ready(()) => {}
        }
        let expected = if name == "hang" {
            json!([])
        } else {
            json!([3])
        };
        assert_eq!(check().await.unwrap(), expected);
        if name == "hang" {
            sleep(Duration::from_millis(1050)).await;
        }
        // The timeout or the reply is now ready too. The explicit cancel
        // wins the wait, but only the still outstanding ID gets a notice.
        cancel.cancel();
        assert!(matches!(pending.await, Err(Error::Cancelled)));
        assert_eq!(check().await.unwrap(), json!([3]));
    }
    c.close().await;
}

#[tokio::test]
async fn initialization_failure_and_missing_executable() {
    for missing in [false, true] {
        let mut cfg = config();
        cfg.env.insert("VERSION".into(), "unknown".into());
        if missing {
            cfg.command = "nonexistent-pet-mcp-command".into();
        }
        let c = Client::new(cfg);
        assert!(matches!(
            c.request("initialize", json!({}), &CancellationToken::new())
                .await,
            Err(Error::Protocol(_) | Error::Spawn(_))
        ));
        c.close().await;
    }
}

#[tokio::test]
async fn admission_bounds_and_close_interrupt_queue() {
    let c = Arc::new(Client::new(Config {
        max_concurrency: Some(1),
        ..config()
    }));
    let mut tasks = tokio::task::JoinSet::new();
    for _ in 0..257 {
        let c = c.clone();
        tasks.spawn(async move {
            c.request(
                "tools/call",
                json!({"name":"hang"}),
                &CancellationToken::new(),
            )
            .await
        });
    }
    assert!(matches!(
        tasks.join_next().await.unwrap().unwrap(),
        Err(Error::Busy)
    ));
    c.close().await;
    while let Some(r) = tasks.join_next().await {
        assert!(matches!(r.unwrap(), Err(Error::Closed)));
    }
}
