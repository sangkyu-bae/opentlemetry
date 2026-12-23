package com.example.otel.order.async;

import io.opentelemetry.api.trace.Span;
import jakarta.annotation.PreDestroy;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

/**
 * 실험 003: 스레드 경계별 context 전파 관측용 엔드포인트.
 * kind = spring-async | virtual-thread | vt-executor | completable-future
 */
@RestController
public class AsyncProbeController {

    private final AsyncWorker asyncWorker;
    private final AsyncWork work;
    // Spring 이 관리하지 않는 가상 스레드 실행기 (TaskDecorator 적용 대상 아님)
    private final ExecutorService rawVirtualThreadExecutor = Executors.newVirtualThreadPerTaskExecutor();

    public AsyncProbeController(AsyncWorker asyncWorker, AsyncWork work) {
        this.asyncWorker = asyncWorker;
        this.work = work;
    }

    @PostMapping("/async-probe")
    public Map<String, String> probe(@RequestParam String kind) {
        switch (kind) {
            case "spring-async" -> asyncWorker.run(kind);
            case "virtual-thread" -> Thread.ofVirtual().name("raw-vt").start(() -> work.run(kind));
            case "vt-executor" -> rawVirtualThreadExecutor.submit(() -> work.run(kind));
            case "completable-future" -> CompletableFuture.runAsync(() -> work.run(kind));
            default -> throw new IllegalArgumentException("unknown kind: " + kind);
        }
        return Map.of("kind", kind, "requestTraceId", Span.current().getSpanContext().getTraceId());
    }

    @PreDestroy
    void shutdown() {
        rawVirtualThreadExecutor.close();
    }
}
