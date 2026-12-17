package api

import "encoding/json"

// Facts describes the host (tests/contract/README.md). Every key is
// optional: a nil pointer or an empty string is left out of the JSON.
type Facts struct {
	CPUCount         *int     `json:"cpu_count,omitempty"`
	CPUPercent       *float64 `json:"cpu_percent,omitempty"`
	MemoryTotalBytes *uint64  `json:"memory_total_bytes,omitempty"`
	MemoryFreeBytes  *uint64  `json:"memory_free_bytes,omitempty"`
	DiskTotalBytes   *uint64  `json:"disk_total_bytes,omitempty"`
	DiskFreeBytes    *uint64  `json:"disk_free_bytes,omitempty"`
	Kernel           string   `json:"kernel,omitempty"`
	DockerOK         *bool    `json:"docker_ok,omitempty"`
	DockerError      string   `json:"docker_error,omitempty"`
	// IsolationOK is the start-up check that lab isolation can work; nil when not
	// known yet. IsolationError says why it cannot.
	IsolationOK    *bool  `json:"isolation_ok,omitempty"`
	IsolationError string `json:"isolation_error,omitempty"`
	// Virtualization is what systemd-detect-virt says ("none", "kvm", "lxc"...); UserNamespace
	// is true when the daemon runs in a user namespace (unprivileged container); KVM is whether
	// /dev/kvm exists, needed by VM-based images.
	Virtualization string `json:"virtualization,omitempty"`
	UserNamespace  *bool  `json:"user_namespace,omitempty"`
	KVM            *bool  `json:"kvm,omitempty"`
	// InotifyInstances and InotifyWatches are fs.inotify.max_user_instances and
	// max_user_watches: each Cisco XRd needs about 4000 of each, and fails to start below.
	InotifyInstances *uint64 `json:"inotify_max_user_instances,omitempty"`
	InotifyWatches   *uint64 `json:"inotify_max_user_watches,omitempty"`
	// DestroyChecksLabID says that this daemon reads the lab_id of lab.destroy and refuses to
	// remove what belongs to another lab: NetStudio sends the key only then, since an older
	// daemon refuses a payload with a key it does not know.
	DestroyChecksLabID *bool `json:"destroy_checks_lab_id,omitempty"`
}

// Report is what the daemon says about its host: versions and facts. It is the body of the
// enroll and heartbeat calls (with more keys) and the result of a host.facts job.
type Report struct {
	DaemonVersion string `json:"daemon_version,omitempty"`
	DockerVersion string `json:"docker_version,omitempty"`
	ClabVersion   string `json:"clab_version,omitempty"`
	Facts         *Facts `json:"facts,omitempty"`
}

// EnrollRequest is the body of POST /enroll.
type EnrollRequest struct {
	Token string `json:"token,omitempty"`
	Report
}

// EnrollHost names the host NetStudio enrolled the daemon for.
type EnrollHost struct {
	ID   int64  `json:"id"`
	Name string `json:"name"`
}

// EnrollResponse carries the daemon credential, shown once.
type EnrollResponse struct {
	DaemonID          int64      `json:"daemon_id"`
	Secret            string     `json:"secret"`
	Host              EnrollHost `json:"host"`
	HeartbeatInterval int        `json:"heartbeat_interval"`
}

// Progress is the progress of a running job, sent with the heartbeat.
type Progress struct {
	Percent int    `json:"percent"`
	Message string `json:"message"`
}

// JobProgress is one running job in a heartbeat.
type JobProgress struct {
	ID       int64    `json:"id"`
	Progress Progress `json:"progress"`
}

// HeartbeatRequest is the body of POST /heartbeat. Jobs nil leaves the key out; an empty,
// non-nil slice sends "jobs": [] (no job running).
type HeartbeatRequest struct {
	Report
	Jobs []JobProgress `json:"jobs"`
	// JobTypes are the job types the daemon has a handler for, sorted: NetStudio
	// offers only what the daemon knows, such as daemon.upgrade.
	JobTypes []string `json:"job_types,omitempty"`
}

// MarshalJSON leaves "jobs" out only when Jobs is nil.
func (r HeartbeatRequest) MarshalJSON() ([]byte, error) {
	wire := struct {
		Report
		Jobs     *[]JobProgress `json:"jobs,omitempty"`
		JobTypes []string       `json:"job_types,omitempty"`
	}{Report: r.Report, JobTypes: r.JobTypes}
	if r.Jobs != nil {
		wire.Jobs = &r.Jobs
	}
	return json.Marshal(wire)
}

// HeartbeatResponse gives the host status NetStudio computed.
type HeartbeatResponse struct {
	HostStatus string `json:"host_status"`
	// CancelJobs are the running jobs NetStudio ended while the daemon still runs them (a
	// start cancelled by a stop): the daemon stops their handlers. Absent from an older server.
	CancelJobs []int64 `json:"cancel_jobs,omitempty"`
}

// Job is a job of the host queue, as /jobs/next and /claim and /result return it.
type Job struct {
	ID          int64           `json:"id"`
	Type        string          `json:"type"`
	Payload     json.RawMessage `json:"payload"`
	OperationID int64           `json:"operation_id"`
	Sequence    int             `json:"sequence"`
	Attempt     int             `json:"attempt"`
	Status      string          `json:"status"`
}

// Job statuses the daemon acts on.
const (
	JobQueued    = "queued"
	JobClaimed   = "claimed"
	JobRunning   = "running"
	JobSucceeded = "succeeded"
	JobFailed    = "failed"
)

// LogRequest is the body of POST /jobs/<id>/log. Seq numbers the first line within the
// claim (1, 2...): NetStudio skips lines it already stored, so a call sent again after a lost
// answer adds nothing twice, and a gap tells it lines were dropped. 0 leaves it out.
type LogRequest struct {
	Seq   int64    `json:"seq,omitempty"`
	Lines []string `json:"lines"`
}

// ResultRequest is the body of POST /jobs/<id>/result. A failed job needs Error.
type ResultRequest struct {
	Status string          `json:"status"`
	Result json.RawMessage `json:"result,omitempty"`
	Error  string          `json:"error,omitempty"`
}

// Inventory is the body of POST /inventory: what is on the host.
type Inventory struct {
	Images     []InventoryImage     `json:"images"`
	Labs       []InventoryLab       `json:"labs"`
	Containers []InventoryContainer `json:"containers"`
	Volumes    []InventoryVolume    `json:"volumes"`
	Ports      []InventoryPort      `json:"ports"`
	// Networks are the Docker networks of the host a lab may use as its external management
	// network. Nil (left out) for a daemon that cannot list
	// them; an empty list when the host has none. Optional both ways.
	Networks *[]InventoryNetwork `json:"networks,omitempty"`
}

// InventoryNetwork is a Docker network of the host that NetStudio did not create: its
// driver, IPv4 subnet and gateway (the address of the host on it), its Linux bridge, the
// host interfaces that are ports of that bridge (a physical NIC bridged to the outside),
// whether Docker masquerades its subnet, the containers attached to it with their address,
// and the DOCKER-USER rules commented "set by containerlab" that name its bridge (optional:
// an older daemon sends none).
type InventoryNetwork struct {
	Name       string              `json:"name"`
	Driver     string              `json:"driver"`
	Subnet     string              `json:"subnet"`
	Gateway    string              `json:"gateway"`
	IPRange    string              `json:"ip_range,omitempty"`
	Bridge     string              `json:"bridge,omitempty"`
	Interfaces []string            `json:"interfaces,omitempty"`
	Masquerade bool                `json:"masquerade"`
	Containers []InventoryEndpoint `json:"containers,omitempty"`
	ClabRules  []string            `json:"clab_rules,omitempty"`
}

// InventoryEndpoint is a container attached to a network, with its IPv4 address there.
type InventoryEndpoint struct {
	Name string `json:"name"`
	IPv4 string `json:"ipv4"`
}

// InventoryImage is a Docker image on the host, one item per reference (repository:tag).
// NetStudio recognises a library image by the reference plus the ID (classic image store) or
// the layers, RootFS.Layers of docker image inspect (containerd image store).
type InventoryImage struct {
	Reference string   `json:"reference"`
	ID        string   `json:"id"`
	SizeBytes int64    `json:"size_bytes"`
	Layers    []string `json:"layers,omitempty"`
}

// InventoryLab is a containerlab lab on the host (its containers carry the containerlab
// label); NetstudioLabID is nil for a lab NetStudio did not deploy (no netstudio.lab label on
// its management network). Network and Subnet are its management network and that
// network's IPv4 subnet ("" when its nodes have none). For a lab NetStudio did not deploy,
// TopologyFile is the clab-topo-file label of its containers and TopologyNodes the nodes that
// file declares (left out when it cannot be read): NetStudio groups the hand-run labs whose
// nodes all appear in the file of another one (Manage).
type InventoryLab struct {
	Name           string   `json:"name"`
	NetstudioLabID *int64   `json:"netstudio_lab_id"`
	Nodes          []string `json:"nodes"`
	Network        string   `json:"network"`
	Subnet         string   `json:"subnet"`
	TopologyFile   string   `json:"topology_file,omitempty"`
	TopologyNodes  []string `json:"topology_nodes,omitempty"`
}

// InventoryContainer is a lab container on the host: Node is its containerlab node name,
// State the Docker container state, Kind, TopologyFile and ImageID its clab-node-kind and
// clab-topo-file labels and the id of its image (each left out when empty). Health is the
// Docker healthcheck status of a running container (starting, healthy, unhealthy; left out
// without a healthcheck) and SSHReady the SSH probe of its management address (left out when
// it was not probed: not running, no address on the lab management network).
// Both optional both ways.
type InventoryContainer struct {
	ID           string `json:"id"`
	Name         string `json:"name"`
	State        string `json:"state"`
	Lab          string `json:"lab"`
	Node         string `json:"node"`
	Kind         string `json:"kind,omitempty"`
	ImageID      string `json:"image_id,omitempty"`
	TopologyFile string `json:"topology_file,omitempty"`
	Health       string `json:"health,omitempty"`
	SSHReady     *bool  `json:"ssh_ready,omitempty"`
	// ServicePorts is the TCP check of each published node port on the management address
	// ("57400/tcp": true), left out when not probed.
	ServicePorts map[string]bool `json:"service_ports,omitempty"`
}

// ReadinessReport is the body of POST /readiness: the health and SSH
// probe of the lab containers, sent every 30 s while a node is booting or not SSH ready.
type ReadinessReport struct {
	Containers []ReadinessContainer `json:"containers"`
}

// ReadinessContainer is one lab container of a readiness report: LabID is the NetStudio lab
// of its management network label (left out for a lab NetStudio did not label), the other
// keys as in InventoryContainer.
type ReadinessContainer struct {
	ID       string `json:"id"`
	Lab      string `json:"lab"`
	LabID    *int64 `json:"lab_id,omitempty"`
	Node     string `json:"node"`
	State    string `json:"state"`
	Health   string `json:"health,omitempty"`
	SSHReady *bool  `json:"ssh_ready,omitempty"`
	// ServicePorts as in InventoryContainer.
	ServicePorts map[string]bool `json:"service_ports,omitempty"`
}

// InventoryVolume is a Docker volume labelled netstudio.lab.
type InventoryVolume struct {
	Name      string `json:"name"`
	LabID     int64  `json:"lab_id"`
	SizeBytes int64  `json:"size_bytes"`
	RefCount  int    `json:"ref_count"`
}

// InventoryPort is a host port bound by a container or another process.
type InventoryPort struct {
	Port     int    `json:"port"`
	Protocol string `json:"protocol"`
	Holder   string `json:"holder"`
}

// UploadStartRequest is the body of POST /builds/<id>/archive.
type UploadStartRequest struct {
	SizeBytes int64 `json:"size_bytes"`
}

// UploadState is NetStudio's state of the upload of a build archive: the next chunk starts at
// ReceivedBytes and holds at most ChunkSize bytes. Status is receiving, verifying (the whole
// archive arrived), done or failed (StatusMessage says why).
type UploadState struct {
	ID            int64  `json:"id"`
	SizeBytes     int64  `json:"size_bytes"`
	ReceivedBytes int64  `json:"received_bytes"`
	ChunkSize     int64  `json:"chunk_size"`
	Status        string `json:"status"`
	StatusMessage string `json:"status_message"`
}
