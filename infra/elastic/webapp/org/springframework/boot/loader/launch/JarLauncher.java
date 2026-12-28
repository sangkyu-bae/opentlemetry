package org.springframework.boot.loader.launch;

/** 진짜 Spring Boot 가 아니다. 기본 룰이 이 클래스 이름을 실행 인자에서 찾는지 확인하려고 이름만 맞췄다. */
public class JarLauncher {
    public static void main(String[] args) throws Exception {
        lab.VulnApp.main(args);
    }
}
