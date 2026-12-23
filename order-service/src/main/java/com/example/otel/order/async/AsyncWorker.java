package com.example.otel.order.async;

import org.springframework.scheduling.annotation.Async;
import org.springframework.stereotype.Component;

/** @Async 프록시를 타도록 별도 빈으로 분리 (self-invocation 회피). */
@Component
public class AsyncWorker {

    private final AsyncWork work;

    public AsyncWorker(AsyncWork work) {
        this.work = work;
    }

    @Async
    public void run(String kind) {
        work.run(kind);
    }
}
