package com.example.otel.order;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.kafka.clients.admin.NewTopic;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.kafka.core.KafkaTemplate;
import org.springframework.stereotype.Component;

/**
 * 주문 완료 이벤트를 Kafka 로 발행한다 (실험 002).
 * KafkaTemplate 은 Boot 가 자동 구성한 빈을 주입받는다 — spring.kafka.template.observation-enabled 가
 * 적용되는 대상은 이 auto-configured 템플릿이다.
 */
@Component
public class OrderEventPublisher {

    public static final String TOPIC = "order-placed";
    private static final Logger log = LoggerFactory.getLogger(OrderEventPublisher.class);

    private final KafkaTemplate<String, String> kafkaTemplate;
    private final ObjectMapper objectMapper;

    public OrderEventPublisher(KafkaTemplate<String, String> kafkaTemplate, ObjectMapper objectMapper) {
        this.kafkaTemplate = kafkaTemplate;
        this.objectMapper = objectMapper;
    }

    public void publish(PurchaseOrder order) {
        String payload = toJson(new OrderPlacedEvent(order.getId(), order.getProductId(), order.getQuantity(), order.getStatus()));
        kafkaTemplate.send(TOPIC, String.valueOf(order.getId()), payload)
                .whenComplete((result, ex) -> {
                    if (ex != null) {
                        log.error("order event publish failed orderId={}", order.getId(), ex);
                    }
                });
    }

    private String toJson(OrderPlacedEvent event) {
        try {
            return objectMapper.writeValueAsString(event);
        } catch (JsonProcessingException e) {
            throw new IllegalStateException(e);
        }
    }

    public record OrderPlacedEvent(Long orderId, Long productId, long quantity, String status) {
    }

    @Configuration(proxyBeanMethods = false)
    static class TopicConfig {

        @Bean
        NewTopic orderPlacedTopic() {
            return new NewTopic(TOPIC, 1, (short) 1);
        }
    }
}
