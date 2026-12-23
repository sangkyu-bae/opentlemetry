package com.example.otel.order.async;

import io.opentelemetry.api.OpenTelemetry;
import io.opentelemetry.api.trace.Span;
import io.opentelemetry.api.trace.Tracer;
import io.opentelemetry.context.Scope;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.stereotype.Component;

/**
 * 비동기로 실행될 작업 본문. 어느 스레드에서 실행되든 같은 방식으로
 * leaf span(async.work) 과 로그를 남겨 context 전파 여부를 관측한다.
 */
@Component
public class AsyncWork {

    private static final Logger log = LoggerFactory.getLogger(AsyncWork.class);

    private final Tracer tracer;

    public AsyncWork(OpenTelemetry openTelemetry) {
        this.tracer = openTelemetry.getTracer("com.example.otel.order.async");
    }

    public void run(String kind) {
        Thread thread = Thread.currentThread();
        // span 생성 전에 읽어야 "물려받은" context 를 볼 수 있다
        String inheritedTraceId = Span.current().getSpanContext().getTraceId();
        Span span = tracer.spanBuilder("async.work")
                .setAttribute("app.async.kind", kind)
                .setAttribute("app.thread.name", thread.getName())
                .setAttribute("app.thread.virtual", thread.isVirtual())
                .setAttribute("app.inherited.trace_id", inheritedTraceId)
                .startSpan();
        try (Scope ignored = span.makeCurrent()) {
            log.info("async work kind={} thread={} virtual={} inheritedTraceId={}",
                    kind, thread.getName(), thread.isVirtual(), inheritedTraceId);
            Thread.sleep(20);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } finally {
            span.end();
        }
    }
}
