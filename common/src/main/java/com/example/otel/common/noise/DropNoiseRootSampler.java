package com.example.otel.common.noise;

import io.opentelemetry.api.common.Attributes;
import io.opentelemetry.api.trace.SpanKind;
import io.opentelemetry.context.Context;
import io.opentelemetry.sdk.trace.data.LinkData;
import io.opentelemetry.sdk.trace.samplers.Sampler;
import io.opentelemetry.sdk.trace.samplers.SamplingResult;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/**
 * span 이름으로 노이즈 root 를 버리는 Sampler.
 * 가설 N2 검증을 위해 "샘플링 판단 시점에 sampler 가 실제로 본 이름·kind·attribute 키"를 처음 몇 건 로그로 남긴다.
 */
class DropNoiseRootSampler implements Sampler {

    private static final Logger log = LoggerFactory.getLogger(DropNoiseRootSampler.class);
    private static final int MAX_LOGGED = 30;

    private final Set<String> logged = ConcurrentHashMap.newKeySet();

    @Override
    public SamplingResult shouldSample(Context parentContext, String traceId, String name, SpanKind spanKind,
                                       Attributes attributes, List<LinkData> parentLinks) {
        String seen = "name='" + name + "' kind=" + spanKind + " attributeKeys=" + attributes.asMap().keySet();
        if (logged.size() < MAX_LOGGED && logged.add(seen)) {
            log.info("sampler saw root {}", seen);
        }
        boolean noise = name.contains("/actuator") || name.startsWith("task ");
        return noise ? SamplingResult.drop() : SamplingResult.recordAndSample();
    }

    @Override
    public String getDescription() {
        return "DropNoiseRootSampler";
    }
}
