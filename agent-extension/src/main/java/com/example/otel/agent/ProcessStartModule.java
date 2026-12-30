package com.example.otel.agent;

import static net.bytebuddy.matcher.ElementMatchers.named;
import static net.bytebuddy.matcher.ElementMatchers.takesArguments;

import io.opentelemetry.api.GlobalOpenTelemetry;
import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.javaagent.extension.ignore.IgnoredTypesBuilder;
import io.opentelemetry.javaagent.extension.ignore.IgnoredTypesConfigurer;
import io.opentelemetry.javaagent.extension.instrumentation.InstrumentationModule;
import io.opentelemetry.javaagent.extension.instrumentation.TypeInstrumentation;
import io.opentelemetry.javaagent.extension.instrumentation.TypeTransformer;
import java.util.List;
import java.util.UUID;
import net.bytebuddy.asm.Advice;
import net.bytebuddy.description.type.TypeDescription;
import net.bytebuddy.matcher.ElementMatcher;

/**
 * JVM 이 프로세스를 띄울 때마다 일회용 번호를 환경 변수로 붙이고, 같은 번호를 로그로 남긴다. Runtime.exec 도 안에서 ProcessBuilder.start 를 부른다.
 * 서버를 감시하는 쪽(Elastic Defend)이 이 환경 변수를 기록하므로 둘을 이을 수 있다. pid 는 컨테이너 안과 밖이 달라서 쓰지 못한다 (실험 017).
 * span 이 아니라 로그인 이유: span 은 샘플링에서 빠질 수 있고, 공격자가 traceparent 헤더로 빼게 만들 수도 있다 (실험 016).
 */
public class ProcessStartModule extends InstrumentationModule implements TypeInstrumentation, IgnoredTypesConfigurer {
    static final String SCOPE = "app.process-start";

    public ProcessStartModule() {
        super("process-start");
    }

    /** Agent 는 java.* 를 건드리지 않게 되어 있어서 이 클래스만 풀어 준다. */
    @Override
    public void configure(IgnoredTypesBuilder builder) {
        builder.allowClass("java.lang.ProcessBuilder");
    }

    @Override
    public List<TypeInstrumentation> typeInstrumentations() {
        return List.of(this);
    }

    @Override
    public ElementMatcher<TypeDescription> typeMatcher() {
        return named("java.lang.ProcessBuilder");
    }

    @Override
    public void transform(TypeTransformer transformer) {
        // start() 와 startPipeline() 이 모두 부르는 private start(Redirect[])
        transformer.applyAdviceToMethod(named("start").and(takesArguments(1)), getClass().getName() + "$StartAdvice");
    }

    /** JDK 클래스 안에 그대로 복사되는 코드라 이 모듈의 다른 클래스를 쓸 수 없다. 요청 정보는 {@link WebRequest} 가 나중에 붙인다. */
    public static class StartAdvice {
        @Advice.OnMethodEnter(suppress = Throwable.class)
        public static String enter(@Advice.This ProcessBuilder builder) {
            String id = UUID.randomUUID().toString();
            builder.environment().put("APP_CHILD_ID", id);
            return id;
        }

        @Advice.OnMethodExit(suppress = Throwable.class)
        public static void exit(@Advice.This ProcessBuilder builder, @Advice.Enter String id, @Advice.Return Process process) {
            // process.pid 는 쓰지 않는다. 기록을 남긴 JVM 자신의 pid 로 이미 쓰는 이름이라, 저장소가 둘을 구분하지 못했다
            GlobalOpenTelemetry.get().getLogsBridge().get("app.process-start").logRecordBuilder()
                    .setBody("process started")
                    .setAttribute(AttributeKey.stringKey("app.child.id"), id)
                    .setAttribute(AttributeKey.longKey("app.child.pid"), process.pid())
                    .setAttribute(AttributeKey.stringKey("app.child.command_line"), String.join(" ", builder.command()))
                    .emit();
        }
    }
}
