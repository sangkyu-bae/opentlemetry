package lab;

import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;

/**
 * 실험 012: 원격 코드 실행 취약점이 있는 웹 앱을 흉내 낸다. 일부러 취약하게 만들었다.
 * 실험용 VM 안에서 127.0.0.1 로만 연다. 다른 곳에서 쓰지 않는다.
 */
public class VulnApp {
    public static void main(String[] args) throws Exception {
        HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", Integer.getInteger("port")), 0);
        server.createContext("/hello", x -> {
            x.sendResponseHeaders(200, -1);
            x.close();
        });
        server.createContext("/run", x -> {
            String cmd = URLDecoder.decode(x.getRequestURI().getRawQuery(), StandardCharsets.UTF_8);
            new ProcessBuilder("sh", "-c", cmd).redirectErrorStream(true)
                    .redirectOutput(ProcessBuilder.Redirect.DISCARD).start();
            x.sendResponseHeaders(200, -1);
            x.close();
        });
        server.start();
    }
}
