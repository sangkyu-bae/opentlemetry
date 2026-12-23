package com.example.otel.order.scheduled;

import com.example.otel.order.InventoryClient;
import com.example.otel.order.PurchaseOrderRepository;
import io.opentelemetry.api.trace.Span;
import java.util.concurrent.atomic.AtomicLong;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.context.annotation.Configuration;
import org.springframework.scheduling.annotation.EnableScheduling;
import org.springframework.scheduling.annotation.Scheduled;

/**
 * 실험 004: @Scheduled 실행마다 trace 가 어떻게 만들어지는지 관측한다.
 * 다른 실험에 노이즈가 되지 않도록 app.scheduled.enabled=true 일 때만 켜진다.
 */
@Configuration(proxyBeanMethods = false)
@EnableScheduling
@ConditionalOnProperty(name = "app.scheduled.enabled", havingValue = "true")
public class StockSyncJob {

    private static final Logger log = LoggerFactory.getLogger(StockSyncJob.class);

    private final InventoryClient inventoryClient;
    private final PurchaseOrderRepository orderRepository;
    private final AtomicLong runs = new AtomicLong();

    public StockSyncJob(InventoryClient inventoryClient, PurchaseOrderRepository orderRepository) {
        this.inventoryClient = inventoryClient;
        this.orderRepository = orderRepository;
    }

    @Scheduled(fixedDelay = 2000, initialDelay = 2000)
    public void syncStock() {
        long run = runs.incrementAndGet();
        Thread thread = Thread.currentThread();
        // 외부 호출 전에 읽어야 "스케줄러가 열어 준" context 를 본다
        String traceId = Span.current().getSpanContext().getTraceId();
        long stock = inventoryClient.stock(1L);
        long orders = orderRepository.count();
        log.info("scheduled tick run={} thread={} virtual={} traceId={} stock={} orders={}",
                run, thread.getName(), thread.isVirtual(), traceId, stock, orders);
    }
}
