package com.example.otel.inventory;

import jakarta.persistence.Entity;
import jakarta.persistence.Id;

@Entity
public class Product {

    @Id
    private Long id;
    private String name;
    private long stock;

    protected Product() {
    }

    public Product(Long id, String name, long stock) {
        this.id = id;
        this.name = name;
        this.stock = stock;
    }

    public boolean reserve(long quantity) {
        if (stock < quantity) {
            return false;
        }
        stock -= quantity;
        return true;
    }

    public Long getId() {
        return id;
    }

    public String getName() {
        return name;
    }

    public long getStock() {
        return stock;
    }
}
