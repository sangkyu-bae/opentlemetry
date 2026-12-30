package com.example.otel.agent;

import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.api.common.Attributes;
import io.opentelemetry.api.common.AttributesBuilder;
import io.opentelemetry.context.Context;
import io.opentelemetry.context.ContextKey;
import io.opentelemetry.instrumentation.api.incubator.instrumenter.InstrumenterCustomizer;
import io.opentelemetry.instrumentation.api.incubator.instrumenter.InstrumenterCustomizer.InstrumentationType;
import io.opentelemetry.instrumentation.api.incubator.instrumenter.InstrumenterCustomizerProvider;
import io.opentelemetry.instrumentation.api.instrumenter.OperationListener;
import io.opentelemetry.sdk.autoconfigure.spi.AutoConfigurationCustomizer;
import io.opentelemetry.sdk.autoconfigure.spi.AutoConfigurationCustomizerProvider;
import io.opentelemetry.sdk.logs.LogRecordProcessor;
import java.util.List;
import java.util.Map;

/**
 * 처리 중인 웹 요청의 정보를 Context 에 넣어 두었다가, 프로세스를 띄운 기록에 붙인다.
 * SERVER span 에서 읽지 않는다. 샘플링에서 빠진 span 에는 값이 없기 때문이다. OperationListener 는 샘플링과 관계없이 불린다.
 */
public class WebRequest implements InstrumenterCustomizerProvider, AutoConfigurationCustomizerProvider, OperationListener {
    private static final ContextKey<Request> KEY = ContextKey.named("app-web-request");
    private static final AttributeKey<Boolean> ENDED = AttributeKey.booleanKey("app.request.ended");
    // 쿼리에는 토큰이나 검색어가 있을 수 있어서 남기지 않는다
    private static final List<AttributeKey<String>> COPIED = List.of(AttributeKey.stringKey("http.request.method"), AttributeKey.stringKey("url.path"));
    private static final Map<String, AttributeKey<String>> HEADERS = Map.of(
            // 앞단의 웹 서버가 TCP 연결의 IP 로 덮어쓴다. X-Forwarded-For 는 보내는 쪽이 마음대로 적는다
            "x-real-ip", AttributeKey.stringKey("client.address"),
            // 앞단의 웹 서버가 붙이는 요청 번호. 접근 로그의 같은 번호와 IP 가 맞는지 대조한다
            "x-request-id", AttributeKey.stringKey("app.request.id"),
            // 브라우저가 붙인다. cross-site 면 다른 사이트의 링크나 폼이 만든 요청이라, 보낸 사람이 공격자가 아닐 수 있다
            "sec-fetch-site", AttributeKey.stringKey("app.request.fetch_site"));

    private static final class Request {
        final Attributes attributes;
        volatile boolean ended;

        Request(Attributes attributes) {
            this.attributes = attributes;
        }
    }

    @Override
    public void customize(InstrumenterCustomizer customizer) {
        if (customizer.hasType(InstrumentationType.HTTP_SERVER)) {
            customizer.addOperationMetrics(meter -> this);
        }
    }

    @Override
    public Context onStart(Context context, Attributes attributes, long nanos) {
        AttributesBuilder picked = Attributes.builder();
        COPIED.forEach(key -> picked.put(key, attributes.get(key)));
        HEADERS.forEach((header, key) -> {
            List<String> values = attributes.get(AttributeKey.stringArrayKey("http.request.header." + header));
            // 헤더를 두 번 보내 헷갈리게 할 수 있다. 하나일 때만 믿는다
            picked.put(key, values != null && values.size() == 1 ? values.get(0) : null);
        });
        return context.with(KEY, new Request(picked.build()));
    }

    /** 요청이 끝난 뒤에도 Context 는 다른 스레드에 남을 수 있다. 끝난 요청이면 남의 것일 수 있어서 표시한다. */
    @Override
    public void onEnd(Context context, Attributes attributes, long nanos) {
        Request request = context.get(KEY);
        if (request != null) {
            request.ended = true;
        }
    }

    @Override
    public void customize(AutoConfigurationCustomizer config) {
        config.addPropertiesSupplier(() -> Map.of("otel.instrumentation.http.server.capture-request-headers", String.join(",", HEADERS.keySet())));
        LogRecordProcessor addRequest = (context, record) -> {
            Request request = context.get(KEY);
            if (request != null && record.getInstrumentationScopeInfo().getName().equals(ProcessStartModule.SCOPE)) {
                record.setAllAttributes(request.attributes).setAttribute(ENDED, request.ended);
            }
        };
        config.addLogRecordProcessorCustomizer((next, properties) -> LogRecordProcessor.composite(addRequest, next));
    }
}
