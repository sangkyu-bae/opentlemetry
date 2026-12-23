package com.example.otel.common.noise;

import io.opentelemetry.sdk.trace.samplers.Sampler;
import org.springframework.boot.autoconfigure.condition.ConditionalOnClass;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

/**
 * 실험 005 ②(micrometer): Boot 의 기본 Sampler(otelSampler, @ConditionalOnMissingBean)를 대체한다.
 * root 는 이름으로 판단하고, 자식은 부모의 결정을 따른다(parentBased) → 버린 root 의 하위 span 과
 * 다운스트림 서비스(traceparent sampled=0)도 함께 버려진다.
 * SDK 가 없는 agent 모드에서는 @ConditionalOnClass 로 건너뛴다.
 */
@Configuration(proxyBeanMethods = false)
@ConditionalOnClass(name = "io.opentelemetry.sdk.trace.samplers.Sampler")
@ConditionalOnProperty(name = "app.noise.sampler", havingValue = "true")
public class NoiseSamplerConfig {

    @Bean
    Sampler noiseSampler() {
        return Sampler.parentBased(new DropNoiseRootSampler());
    }
}
