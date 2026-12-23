package com.example.otel.common;

import io.opentelemetry.api.GlobalOpenTelemetry;
import io.opentelemetry.api.OpenTelemetry;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.context.annotation.Profile;

/**
 * agent 모드 전용: Java Agent가 등록한 GlobalOpenTelemetry를 빈으로 노출한다.
 *
 * <p>@ConditionalOnMissingBean 이 아니라 @Profile 로 분기하는 이유: 사용자 @Configuration 은
 * auto-configuration 보다 먼저 평가되므로, micrometer 모드에서 이 빈이 등록되면
 * Spring Boot 의 OpenTelemetry SDK 빈이 back-off 되어 no-op Global 이 쓰이게 된다.
 */
@Configuration(proxyBeanMethods = false)
@Profile("agent")
public class AgentOpenTelemetryConfig {

    @Bean
    OpenTelemetry openTelemetry() {
        return GlobalOpenTelemetry.get();
    }
}
