package com.example.otel.order;

import io.micrometer.observation.Observation;
import io.micrometer.observation.ObservationRegistry;
import io.opentelemetry.api.OpenTelemetry;
import io.opentelemetry.api.trace.Span;
import io.opentelemetry.api.trace.StatusCode;
import io.opentelemetry.api.trace.Tracer;
import io.opentelemetry.context.Scope;
import java.util.Map;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatusCode;
import org.springframework.stereotype.Component;
import org.springframework.web.client.RestClient;

/**
 * inventory-service 호출 클라이언트.
 *
 * <ul>
 *   <li>{@code builderClient}: Spring 이 주입한 RestClient.Builder 로 생성 (Observation 계측 대상)</li>
 *   <li>{@code rawClient}: RestClient.create() 로 직접 생성 (micrometer 모드에서 전파 누락 가설 검증용)</li>
 * </ul>
 * 호출은 수동 계측 {@code inventory.reserve} 로 감싼다. 방식은 {@link ManualType} 으로 선택:
 * <ul>
 *   <li>OTEL: OTel API Span + makeCurrent()</li>
 *   <li>OBSERVATION: Micrometer Observation API</li>
 * </ul>
 */
@Component
public class InventoryClient {

    private final RestClient builderClient;
    private final RestClient rawClient;
    private final Tracer tracer;
    private final ObservationRegistry observationRegistry;

    public InventoryClient(RestClient.Builder builder,
                           OpenTelemetry openTelemetry,
                           ObservationRegistry observationRegistry,
                           @Value("${inventory.base-url}") String baseUrl) {
        this.builderClient = builder.baseUrl(baseUrl).build();
        this.rawClient = RestClient.create(baseUrl);
        this.tracer = openTelemetry.getTracer("com.example.otel.order");
        this.observationRegistry = observationRegistry;
    }

    public boolean reserve(Long productId, long quantity, ClientType clientType, ManualType manualType) {
        if (manualType == ManualType.OBSERVATION) {
            return Observation.createNotStarted("inventory.reserve", observationRegistry)
                    .lowCardinalityKeyValue("app.http.client", clientType.name().toLowerCase())
                    .highCardinalityKeyValue("app.product.id", String.valueOf(productId))
                    .observe(() -> call(productId, quantity, clientType));
        }
        return reserveWithOtelSpan(productId, quantity, clientType);
    }

    private boolean reserveWithOtelSpan(Long productId, long quantity, ClientType clientType) {
        Span span = tracer.spanBuilder("inventory.reserve")
                .setAttribute("app.product.id", productId)
                .setAttribute("app.quantity", quantity)
                .setAttribute("app.http.client", clientType.name().toLowerCase())
                .startSpan();
        try (Scope ignored = span.makeCurrent()) {
            boolean reserved = call(productId, quantity, clientType);
            span.setAttribute("app.reserved", reserved);
            return reserved;
        } catch (RuntimeException e) {
            span.recordException(e);
            span.setStatus(StatusCode.ERROR);
            throw e;
        } finally {
            span.end();
        }
    }

    /** 실험 004: 수동 span 없이 프레임워크 계측만으로 호출 (스케줄러 root span 아래 붙는지 확인). */
    @SuppressWarnings("unchecked")
    public long stock(Long productId) {
        Map<String, Object> body = builderClient.get()
                .uri("/inventory/{productId}", productId)
                .retrieve()
                .body(Map.class);
        return body == null ? -1 : ((Number) body.get("stock")).longValue();
    }

    @SuppressWarnings("unchecked")
    private boolean call(Long productId, long quantity, ClientType clientType) {
        RestClient client = clientType == ClientType.RAW ? rawClient : builderClient;
        Map<String, Object> body = client.post()
                .uri("/inventory/{productId}/reserve?quantity={quantity}", productId, quantity)
                .retrieve()
                .onStatus(HttpStatusCode::is4xxClientError, (request, response) -> { })
                .body(Map.class);
        return body != null && Boolean.TRUE.equals(body.get("reserved"));
    }

    public enum ClientType {
        BUILDER, RAW
    }

    public enum ManualType {
        OTEL, OBSERVATION
    }
}
