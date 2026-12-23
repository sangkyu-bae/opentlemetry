package com.example.otel.common;

import io.opentelemetry.api.GlobalOpenTelemetry;
import io.opentelemetry.api.OpenTelemetry;
import io.opentelemetry.api.trace.Span;
import io.opentelemetry.api.trace.SpanContext;
import java.lang.management.ManagementFactory;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.Map;
import org.springframework.context.ApplicationContext;
import org.springframework.util.ClassUtils;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

/**
 * 실행 중인 앱에서 "누가 OpenTelemetry 를 소유하고 있는가"를 확인하는 실험용 엔드포인트.
 * 운영 코드에 두면 안 된다.
 */
@RestController
public class OtelDiagnosticsController {

    private static final String MICROMETER_TRACER = "io.micrometer.tracing.Tracer";
    private static final String OTEL_SDK = "io.opentelemetry.sdk.OpenTelemetrySdk";

    private final ApplicationContext context;

    public OtelDiagnosticsController(ApplicationContext context) {
        this.context = context;
    }

    @GetMapping("/debug/otel")
    public Map<String, Object> diagnostics() {
        Map<String, Object> result = new LinkedHashMap<>();
        result.put("activeProfiles", Arrays.asList(context.getEnvironment().getActiveProfiles()));
        result.put("javaAgentAttached", ManagementFactory.getRuntimeMXBean().getInputArguments().stream()
                .anyMatch(arg -> arg.startsWith("-javaagent")));
        result.put("otelSdkOnClasspath", ClassUtils.isPresent(OTEL_SDK, getClass().getClassLoader()));

        Map<String, String> otelBeans = new LinkedHashMap<>();
        context.getBeansOfType(OpenTelemetry.class).forEach((name, bean) -> otelBeans.put(name, bean.getClass().getName()));
        result.put("openTelemetryBeans", otelBeans);
        result.put("micrometerTracerBeans", beanClassesOf(MICROMETER_TRACER));

        // 주의: 아무도 set 하지 않은 상태에서 get() 하면 Global 이 no-op 으로 고정된다.
        OpenTelemetry global = GlobalOpenTelemetry.get();
        result.put("globalOpenTelemetryClass", global.getClass().getName());
        result.put("globalTracerProducesValidSpan", producesValidSpan(global));
        otelBeans.keySet().stream().findFirst().ifPresent(name -> {
            OpenTelemetry bean = context.getBean(name, OpenTelemetry.class);
            result.put("beanIsGlobal", bean == global);
            result.put("beanTracerProducesValidSpan", producesValidSpan(bean));
        });

        SpanContext current = Span.current().getSpanContext();
        result.put("currentSpanValid", current.isValid());
        result.put("currentTraceId", current.getTraceId());
        return result;
    }

    private Map<String, String> beanClassesOf(String className) {
        Map<String, String> beans = new LinkedHashMap<>();
        if (!ClassUtils.isPresent(className, getClass().getClassLoader())) {
            return beans;
        }
        Class<?> type = ClassUtils.resolveClassName(className, getClass().getClassLoader());
        context.getBeansOfType(type).forEach((name, bean) -> beans.put(name, bean.getClass().getName()));
        return beans;
    }

    /**
     * setNoParent() 가 필수: no-op Tracer 는 현재 Context 의 부모 SpanContext 를 그대로 감싸 반환하므로,
     * HTTP 요청 처리 중(부모 span 존재)에 호출하면 no-op 이어도 isValid()==true 가 나온다.
     */
    private static boolean producesValidSpan(OpenTelemetry openTelemetry) {
        Span span = openTelemetry.getTracer("diagnostics").spanBuilder("diagnostics.probe").setNoParent().startSpan();
        try {
            return span.getSpanContext().isValid();
        } finally {
            span.end();
        }
    }
}
