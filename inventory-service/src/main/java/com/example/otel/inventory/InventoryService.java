package com.example.otel.inventory;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.context.event.ApplicationReadyEvent;
import org.springframework.context.event.EventListener;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

@Service
public class InventoryService {

    private static final Logger log = LoggerFactory.getLogger(InventoryService.class);

    private final ProductRepository productRepository;

    public InventoryService(ProductRepository productRepository) {
        this.productRepository = productRepository;
    }

    @EventListener(ApplicationReadyEvent.class)
    public void seed() {
        if (productRepository.count() == 0) {
            productRepository.save(new Product(1L, "keyboard", 1_000_000));
            productRepository.save(new Product(2L, "mouse", 1_000_000));
        }
    }

    @Transactional(readOnly = true)
    public long stock(Long productId) {
        return productRepository.findById(productId)
                .orElseThrow(() -> new IllegalArgumentException("product not found: " + productId))
                .getStock();
    }

    @Transactional
    public ReserveResult reserve(Long productId, long quantity) {
        Product product = productRepository.findById(productId)
                .orElseThrow(() -> new IllegalArgumentException("product not found: " + productId));
        boolean reserved = product.reserve(quantity);
        log.info("reserve productId={} quantity={} reserved={} remaining={}", productId, quantity, reserved, product.getStock());
        return new ReserveResult(productId, quantity, reserved, product.getStock());
    }

    public record ReserveResult(Long productId, long quantity, boolean reserved, long remaining) {
    }
}
