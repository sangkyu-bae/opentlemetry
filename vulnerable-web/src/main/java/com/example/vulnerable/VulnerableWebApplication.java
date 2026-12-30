package com.example.vulnerable;

import jakarta.servlet.http.HttpServletRequest;
import java.io.IOException;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;
import org.springframework.core.task.TaskExecutor;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

/**
 * 실험 017: 원격 코드 실행 취약점이 있는 웹 앱을 흉내 낸다. 일부러 취약하게 만들었다. 다른 곳에서 쓰지 않는다.
 * 주소는 infra/elastic/webapp 의 VulnApp 과 같다. 그쪽은 VM 에서 바로 돌고, 이쪽은 컨테이너로 돈다.
 */
@SpringBootApplication
@RestController
public class VulnerableWebApplication {
    private final TaskExecutor executor;

    VulnerableWebApplication(TaskExecutor executor) {
        this.executor = executor;
    }

    public static void main(String[] args) {
        SpringApplication.run(VulnerableWebApplication.class, args);
    }

    @RequestMapping("/hello")
    void hello(HttpServletRequest request) throws InterruptedException {
        String query = request.getQueryString();
        Thread.sleep(query == null ? 0 : Long.parseLong(query.replaceFirst("ms=", "")));
    }

    @RequestMapping("/run")
    void run(HttpServletRequest request) throws IOException {
        shell(input(request));
    }

    /** 명령이 끝날 때까지 응답하지 않는다. */
    @RequestMapping("/wait")
    void waitFor(HttpServletRequest request) throws IOException, InterruptedException {
        shell(input(request)).waitFor();
    }

    /** 응답을 먼저 하고 다른 스레드에서 실행한다. */
    @RequestMapping("/async")
    void async(HttpServletRequest request) throws IOException {
        String command = input(request);
        executor.execute(() -> {
            try {
                Thread.sleep(1000);
                shell(command);
            } catch (Exception e) {
                throw new IllegalStateException(e);
            }
        });
    }

    /** 정상 기능이지만 값을 검사하지 않아서 명령을 끼워 넣을 수 있다: /ping?host=127.0.0.1;whoami */
    @RequestMapping("/ping")
    void ping(HttpServletRequest request) throws IOException, InterruptedException {
        shell("cat /etc/hosts | grep " + input(request).replaceFirst("host=", "")).waitFor();
    }

    private static String input(HttpServletRequest request) throws IOException {
        return request.getMethod().equals("POST")
                ? new String(request.getInputStream().readAllBytes(), StandardCharsets.UTF_8)
                : URLDecoder.decode(request.getQueryString(), StandardCharsets.UTF_8);
    }

    private static Process shell(String command) throws IOException {
        return new ProcessBuilder("sh", "-c", command).redirectErrorStream(true)
                .redirectOutput(ProcessBuilder.Redirect.DISCARD).start();
    }
}
