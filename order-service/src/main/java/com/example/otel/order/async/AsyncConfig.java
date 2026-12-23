package com.example.otel.order.async;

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
 * ContextPropagatingTaskDecorator 는 io.micrometer:context-propagation 이 필요하므로 micrometer 모드에서만 켠다.
 */
@Configuration(proxyBeanMethods = false)
@EnableAsync
public class AsyncConfig {

    @Bean
    @ConditionalOnProperty(name = "app.async.context-propagation", havingValue = "true")
    TaskDecorator contextPropagatingTaskDecorator() {
        return new ContextPropagatingTaskDecorator();
    }
}
