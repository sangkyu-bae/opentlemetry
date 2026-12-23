package com.example.otel.order.async;

import org.springframework.boot.autoconfigure.condition.ConditionalOnClass;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.core.task.TaskDecorator;
import org.springframework.core.task.support.ContextPropagatingTaskDecorator;
import org.springframework.scheduling.annotation.EnableAsync;

/**
 * 실험 003: @Async 활성화와 context 전파 TaskDecorator 토글.
 *
 * <p>TaskDecorator 빈이 하나뿐이면 Boot 가 자동 구성 applicationTaskExecutor
 * (플랫폼 스레드: ThreadPoolTaskExecutor / 가상 스레드: SimpleAsyncTaskExecutor) 에 적용한다.
 * ContextPropagatingTaskDecorator 는 io.micrometer:context-propagation 이 필요하다. 이 라이브러리는 micrometer-tracing 을 통해 들어오므로
 * agent 모드 jar 에는 없다. 그래서 클래스가 있을 때만 등록한다 (agent 는 decorator 없이 전파된다: 실험 003).
 */
@Configuration(proxyBeanMethods = false)
@EnableAsync
public class AsyncConfig {

    @Bean
    @ConditionalOnClass(name = "io.micrometer.context.ContextSnapshotFactory")
    @ConditionalOnProperty(name = "app.async.context-propagation", havingValue = "true")
    TaskDecorator contextPropagatingTaskDecorator() {
        return new ContextPropagatingTaskDecorator();
    }
}
