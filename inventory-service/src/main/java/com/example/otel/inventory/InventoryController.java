package com.example.otel.inventory;

import com.example.otel.inventory.InventoryService.ReserveResult;
import org.springframework.http.HttpStatus;
import java.util.Map;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

@RestController
public class InventoryController {

    private final InventoryService inventoryService;

    public InventoryController(InventoryService inventoryService) {
        this.inventoryService = inventoryService;
    }

    @GetMapping("/inventory/{productId}")
    public Map<String, Object> stock(@PathVariable Long productId) {
        return Map.of("productId", productId, "stock", inventoryService.stock(productId));
    }

    @PostMapping("/inventory/{productId}/reserve")
    public ResponseEntity<ReserveResult> reserve(@PathVariable Long productId, @RequestParam long quantity) {
        ReserveResult result = inventoryService.reserve(productId, quantity);
        return ResponseEntity.status(result.reserved() ? HttpStatus.OK : HttpStatus.CONFLICT).body(result);
    }
}
