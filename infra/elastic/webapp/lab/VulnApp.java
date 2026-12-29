package lab;

import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.Executors;

/**
 * 실험 012, 015: 원격 코드 실행 취약점이 있는 웹 앱을 흉내 낸다. 일부러 취약하게 만들었다.
 * 127.0.0.1 로만 연다. 실험 015 의 nginx 가 시험용 네트워크의 요청만 넘겨준다. 다른 곳에서 쓰지 않는다.
 */
public class VulnApp {
    public static void main(String[] args) throws Exception {
        HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", Integer.getInteger("port")), 0);
        server.setExecutor(Executors.newVirtualThreadPerTaskExecutor());
        // 평범한 요청. ?ms=50 이면 50ms 동안 일하는 척한다
        server.createContext("/hello", x -> {
            String q = x.getRequestURI().getRawQuery();
            pause(q == null ? 0 : Long.parseLong(q.replaceFirst("ms=", "")));
            ok(x);
        });
        server.createContext("/run", x -> {
            shell(input(x));
            ok(x);
        });
        // 명령이 끝날 때까지 응답하지 않는다
        server.createContext("/wait", x -> {
            join(shell(input(x)));
            ok(x);
        });
        // 응답을 먼저 하고 10초 뒤에 실행한다
        server.createContext("/later", x -> {
            String cmd = input(x);
            ok(x);
            pause(10_000);
            shell(cmd);
        });
        // 정상 기능이지만 값을 검사하지 않아서 명령을 끼워 넣을 수 있다: /ping?host=127.0.0.1;whoami
        server.createContext("/ping", x -> {
            join(shell("ping -c 1 -W 1 " + input(x).replaceFirst("host=", "")));
            ok(x);
        });
        server.start();
    }

    private static String input(HttpExchange x) throws IOException {
        return x.getRequestMethod().equals("POST")
                ? new String(x.getRequestBody().readAllBytes(), StandardCharsets.UTF_8)
                : URLDecoder.decode(x.getRequestURI().getRawQuery(), StandardCharsets.UTF_8);
    }

    private static Process shell(String cmd) throws IOException {
        return new ProcessBuilder("sh", "-c", cmd).redirectErrorStream(true)
                .redirectOutput(ProcessBuilder.Redirect.DISCARD).start();
    }

    private static void ok(HttpExchange x) throws IOException {
        x.sendResponseHeaders(200, -1);
        x.close();
    }

    private static void pause(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }

    private static void join(Process p) {
        try {
            p.waitFor();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }
}
