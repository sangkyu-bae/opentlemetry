package com.example.otel.notification;

import io.opentelemetry.api.trace.Span;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import org.apache.kafka.clients.consumer.ConsumerRecord;
import org.apache.kafka.common.header.Header;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.kafka.annotation.KafkaListener;
import org.springframework.stereotype.Component;

/**
 * order-placed 이벤트 소비자 (실험 002).
 * 전파 수단을 확인하기 위해 수신 레코드의 헤더 이름과 traceparent 값, 처리 시점의 현재 traceId 를 로그로 남긴다.
 */
@Component
public class OrderPlacedListener {

    private static final Logger log = LoggerFactory.getLogger(OrderPlacedListener.class);

    @KafkaListener(topics = "order-placed", groupId = "notification-service")
    public void onOrderPlaced(ConsumerRecord<String, String> record) {
        List<String> headerNames = new ArrayList<>();
        String traceparent = null;
        for (Header header : record.headers()) {
            headerNames.add(header.key());
            if ("traceparent".equals(header.key())) {
                traceparent = new String(header.value(), StandardCharsets.UTF_8);
            }
        }
        log.info("order event received key={} headers={} traceparent={} currentTraceId={}",
                record.key(), headerNames, traceparent, Span.current().getSpanContext().getTraceId());
    }
}
