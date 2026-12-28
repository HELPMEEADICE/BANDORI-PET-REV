use pet_llm::{runtime, Event, Request};
use serde_json::json;
use std::{
    io::{Read, Write},
    net::TcpListener,
    time::Duration,
};

fn serve(status: u16, data: &str, stall: bool) -> Request {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}/v1", listener.local_addr().unwrap());
    let response = format!("HTTP/1.1 {status} test\r\nConnection: close\r\n\r\n{data}");
    std::thread::spawn(move || {
        let (mut socket, _) = listener.accept().unwrap();
        let mut bytes = [0; 4096];
        let _ = socket.read(&mut bytes);
        let _ = socket.write_all(response.as_bytes());
        if stall {
            socket
                .set_read_timeout(Some(Duration::from_secs(3)))
                .unwrap();
            let _ = socket.read(&mut bytes);
        }
    });
    Request::new(&url, Some(json!({"stream":true}))).unwrap()
}

#[test]
fn status_and_redaction() {
    runtime().unwrap().block_on(async{
        for status in [302,400,401,403,404,429,500,502,503]{
            let mut stream=serve(status,"dummy-secret unsupported tool",false).start().unwrap();
            assert!(matches!(stream.recv().await,Some(Event::Http(code,"Unsupported tools")) if code==status));
            assert!(stream.recv().await.is_none());
        }
    })
}

#[test]
fn timeout_cancel_and_disconnect() {
    runtime().unwrap().block_on(async {
        for data in [
            ": keepalive\n\n",
            "data: {\"choices\":[{\"delta\":{\"content\":\"a\"}}]}\n\n",
        ] {
            let mut req = serve(200, data, true);
            req.first = Duration::from_millis(250);
            req.idle = Duration::from_millis(50);
            let mut stream = req.start().unwrap();
            if data.starts_with("data") {
                assert!(matches!(stream.recv().await, Some(Event::Deltas(_))))
            }
            assert!(matches!(stream.recv().await,Some(Event::Error(e)) if e.contains("timeout")));
        }
        let mut stream = serve(200, "", true).start().unwrap();
        stream.cancel.cancel();
        assert!(matches!(stream.recv().await, Some(Event::Cancelled)));
        assert!(stream.recv().await.is_none());
        for data in [
            "",
            "data: broken\n\n",
            "data: {\"choices\":[{\"delta\":{\"content\":\"a\"}}]}\n\n",
        ] {
            let mut stream = serve(200, data, false).start().unwrap();
            loop {
                match stream.recv().await {
                    Some(Event::Deltas(_)) => continue,
                    Some(Event::Error(_)) => break,
                    e => panic!("{e:?}"),
                }
            }
            assert!(stream.recv().await.is_none());
        }
    })
}

#[test]
fn isolation() {
    runtime().unwrap().block_on(async {
        let mut streams: Vec<_> = (0..5)
            .map(|i| {
                serve(
                    200,
                    &format!(
                        "data: {}\n\ndata: [DONE]\n\n",
                        json!({"choices":[{"delta":{"content":i.to_string()}}]})
                    ),
                    false,
                )
                .start()
                .unwrap()
            })
            .collect();
        streams[1].cancel.cancel();
        for (i, s) in streams.iter_mut().enumerate() {
            if i == 1 {
                assert!(matches!(s.recv().await, Some(Event::Cancelled)));
            } else {
                assert!(
                    matches!(s.recv().await,Some(Event::Deltas(v)) if v[0].text==i.to_string())
                );
                assert!(matches!(s.recv().await, Some(Event::Finished(_))));
            }
            assert!(s.recv().await.is_none());
        }
    })
}
