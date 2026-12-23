package com.example.otel.common.noise;

import io.micrometer.observation.ObservationPredicate;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.http.server.observation.ServerRequestObservationContext;

/**
 * 실험 005 ①(micrometer): /actuator 요청의 Observation 자체를 만들지 않는다.
 * Observation 단위로 끄기 때문에 trace 뿐 아니라 http.server.requests 메트릭도 함께 사라진다.
 * agent 모드의 span(Agent 가 Tomcat 을 직접 계측)에는 영향이 없다.
 */
@Configuration(proxyBeanMethods = false)
@ConditionalOnProperty(name = "app.noise.exclude-actuator", havingValue = "true")
public class ExcludeActuatorObservationConfig {

    @Bean
    ObservationPredicate excludeActuatorObservations() {
        return (name, context) -> !(context instanceof ServerRequestObservationContext server
                && server.getCarrier() != null
                && server.getCarrier().getRequestURI().startsWith("/actuator"));
    }
}
