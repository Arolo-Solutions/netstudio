//go:build !linux

package clab

import "context"

// Library is the containerlab library; off Linux every call returns ErrUnsupported.
type Library struct{}

// Deploy returns ErrUnsupported.
func (Library) Deploy(context.Context, string) error { return ErrUnsupported }

// Destroy returns ErrUnsupported.
func (Library) Destroy(context.Context, string) error { return ErrUnsupported }

// DestroyKeep returns ErrUnsupported.
func (Library) DestroyKeep(context.Context, string) error { return ErrUnsupported }

// StopNodes returns ErrUnsupported.
func (Library) StopNodes(context.Context, string, []string) error { return ErrUnsupported }

// StartNodes returns ErrUnsupported.
func (Library) StartNodes(context.Context, string, []string) error { return ErrUnsupported }

// RestartNode returns ErrUnsupported.
func (Library) RestartNode(context.Context, string, string) (Restart, error) {
	return Restart{}, ErrUnsupported
}

// DestroyNodes is not supported here.
func (Library) DestroyNodes(context.Context, string, []string) error { return ErrUnsupported }

// PlanApply is not supported here.
func (Library) PlanApply(context.Context, string) (Plan, error) { return Plan{}, ErrUnsupported }

// Apply is not supported here.
func (Library) Apply(context.Context, string) error { return ErrUnsupported }

// DeleteNetns returns ErrUnsupported.
func (Library) DeleteNetns(string) (bool, error) { return false, ErrUnsupported }

// SaveConfigs returns ErrUnsupported.
func (Library) SaveConfigs(context.Context, string, []string, map[string]Login) ([]Saved, error) {
	return nil, ErrUnsupported
}
